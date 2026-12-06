"""Local search app: python -m vf.server  ->  http://localhost:8765

Search = turn the typed words into vectors and compare them to what was stored at
indexing: SigLIP for the picture, Apple's sound tags + CLAP for the sound. The videos
are never opened here.
"""
import atexit
import gc
import pickle
import difflib
import hashlib
import io
import json
from functools import lru_cache
import os
import random
import re
import signal
import sqlite3
import threading
import time
import unicodedata
import subprocess
import sys
from collections import Counter
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import numpy as np

from . import ask, audio, mapview, corrections, nas, naswalk, dates, dupes, export, facelib, hidden, knowledge, petlib, places, media, trash, luts, model, parts, store, stream, summarize, transcribe, transcripts
from . import photos as photolib
from .parts import SOUND_MIN, UNRELIABLE_SOUNDS, shoot_folder
from . import sync as camsync

ROOT = Path(__file__).resolve().parent.parent
ROOTS = store.CACHE.parent / "roots.json"


def place(folder: str) -> str:
    """Where a clip lives, for context on its page: the folders after the year
    ("2025-06-04-park-day / camera-a"); outside a year folder, its last two folders."""
    parts = Path(folder).parts
    years = [i for i, p in enumerate(parts) if re.fullmatch(r"(19|20)\d\d", p)]
    rest = parts[years[-1] + 1:] if years and years[-1] < len(parts) - 1 else parts[-2:]
    return " / ".join(rest)

WEB = ROOT / "web"
# Below this SigLIP probability a frame isn't a match. Picked on a set of test clips: right
# answers scored 0.006-0.37, wrong ones under 0.005 ("dog", "snow" ~0 everywhere).
MIN_MATCH = 0.005
# ...or a weaker score that stands this many standard deviations above the whole library for
# this search (a clear car scored 3.5, a cat found for "dog" 4.0, motion-blur junk < 3).
STAND_OUT = 3.2
MIN_STAND_OUT = 0.001
# Faded "maybe" row: next best clips down to this z (finds a half-hidden car, a guitar in a corner).
MAYBE = 2.0
MAX_MAYBE = 12
MAX_SPOKEN = 8  # clips added to a picture search only because the words are said in them
PORT = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 8765


SOUND_ONLY = re.compile(r"^\s*(the\s+)?(sound|sounds|noise|noises|bruit|bruits|son|sons)\s+(of|de|d'|du|des)\s*", re.I)
# How close a typed phrase must be to one of Apple's sound names (CLAP text similarity).
# "keyboard clicking" -> typing 0.90, "biking" -> bicycle 0.91; "looking by the window" tops at 0.62.
LABEL_MATCH = 0.78
# "Similar clips" keeps clips at least this similar (two-way frame match), and clearly above
# the clip's typical similarity to the rest (median + this). Tuned on the 56 test clips.
SIMILAR_MIN = 0.80
SIMILAR_ABOVE = 0.07
# Apple Vision parent categories that say nothing on their own.
GENERIC = {"outdoor", "land", "machine", "structure", "people", "material", "conveyance", "portal",
           "liquid", "water_body", "adult", "consumer_electronics", "interior_room", "textile",
           "wood_processed", "optical_equipment", "housewares", "tool"}
# Sound tags too weak or unreliable to count: SOUND_MIN, UNRELIABLE_SOUNDS in vf.parts.


def folder_parts(c):
    """Folder names from the shoot down to the clip's own folder ("2025-05-01-park-walk", "zv-e1")."""
    shoot, folder = Path(c["shoot"]), Path(c["folder"])
    parts = [shoot.name]
    if folder != shoot:
        parts += list(folder.relative_to(shoot).parts)
    return parts


def in_dates(day, rng):
    """rng from dates.parse: None, (start, end), ("day", month, day) or ("yearly", (m, d), (m, d))
    for every year."""
    if rng is None:
        return True
    if not day:
        return False
    if rng[0] == "day":
        return (day.month, day.day) == (rng[1], rng[2])
    if rng[0] == "yearly":  # every year's fall / Christmas; winter and the holidays wrap past New Year
        md, (a, b) = (day.month, day.day), (tuple(rng[1]), tuple(rng[2]))
        return a <= md <= b if a <= b else (md >= a or md <= b)
    return rng[0] <= day <= rng[1]


GENERIC_WORDS = {"person", "man", "woman", "people", "adult", "object", "objects", "thing", "background", "frame"}


def described_actions(captions, n=12):
    """Actions from the clip's overview first, then its moments, without repeats."""
    out = []
    for c in sorted(captions, key=lambda c: c.get("kind") != "overview"):
        for a in c.get("actions") or []:
            if isinstance(a, str) and a.strip() and a.strip().lower() not in out:
                out.append(a.strip().lower())
    return out[:n]


def described_keywords(captions, n=14):
    """Shot type, place, then objects/keywords from the descriptions, most frequent first."""
    seen = Counter()
    for c in captions:
        for k in [c.get("shot"), c.get("place"), *(c.get("objects") or []), *(c.get("keywords") or [])]:
            if isinstance(k, str) and k.strip() and k.strip().lower() not in GENERIC_WORDS:
                seen[k.strip().lower()] += 1
    return [k for k, _ in seen.most_common(n)]


def caption_text(c):
    return " ".join([c.get("description") or "", c.get("shot") or "", c.get("place") or "",
                     *[x for x in (c.get("actions") or []) + (c.get("objects") or []) + (c.get("keywords") or [])
                       if isinstance(x, str)]])


STOP = {"a", "an", "the", "of", "in", "on", "at", "to", "with", "and", "or", "by", "for", "is", "my", "me",
        "his", "her", "their", "its", "i", "im", "someone", "person", "man", "guy", "me",
        "le", "la", "les", "de", "du", "des", "un", "une", "et", "dans", "sur", "avec"}


# Same action, different words (Qwen says "speaking", you type "talking").
LEMMA = {"lying": "lie", "lies": "lie", "laying": "lie", "sitting": "sit", "sits": "sit", "running": "run",
         "getting": "get", "putting": "put", "swimming": "swim", "gazing": "look", "gazes": "look",
         "staring": "look", "stares": "look", "watching": "look", "watches": "look", "looks": "look",
         "looking": "look", "peering": "look", "speaking": "talk", "speaks": "talk", "talks": "talk",
         "talking": "talk", "chatting": "talk", "biking": "ride", "cycling": "ride", "riding": "ride",
         "rides": "ride", "bicycling": "ride", "typing": "type", "types": "type", "sleeping": "sleep",
         "standing": "stand", "stands": "stand", "walking": "walk", "walks": "walk", "holding": "hold",
         "holds": "hold", "cooking": "cook", "eating": "eat", "drinking": "drink", "reading": "read",
         "writing": "write", "playing": "play", "smiling": "smile", "laughing": "laugh", "dancing": "dance",
         "driving": "drive", "using": "use", "uses": "use", "working": "work", "filming": "film",
         "recording": "film", "petting": "pet", "picking": "pick", "picks": "pick", "hugging": "hug", "pointing": "point", "waving": "wave"}
VERBS = set(LEMMA.values())
# Little words inside an action that don't name a target ("looking out", "sitting down").
PARTICLES = {"out", "down", "up", "away", "off", "around", "outside", "inside", "over", "back", "side",
             "into", "through", "toward", "towards", "something", "while"}


OUTWARD = {"out", "outside", "through", "toward", "towards", "into"}


# Same thing, different word ("ride bicycle" should match a search for "ride bike").
SAME_NOUN = {"bicycle": "bike", "bicycles": "bike", "bikes": "bike", "sofa": "couch", "sofas": "couch",
             "smartphone": "phone", "cellphone": "phone", "iphone": "phone", "mobile": "phone",
             "computer": "laptop", "macbook": "laptop", "notebook": "laptop", "mic": "microphone",
             "drapes": "curtain", "curtains": "curtain", "blinds": "curtain", "kitty": "cat", "kitten": "cat",
             "puppy": "dog", "automobile": "car", "cars": "car", "bottles": "bottle", "glasses": "sunglasses"}


@lru_cache(maxsize=None)
def norm(w):
    w = w.lower()
    return LEMMA.get(w) or SAME_NOUN.get(w) or stem(w)


def caption_match(text, cap):
    """Does a shot description say what was searched?

    With an action ("looking by the window"): one of Qwen's actions must be that action and not
    aimed at something else ("looking out window" yes, "looking at camera" no); the other
    words (window) must be somewhere in the description. Without an action ("cat"): the words
    must be inside one entry, or close together in the sentence."""
    q = [norm(w) for w in re.findall(r"\w+", text.lower()) if w not in STOP]
    if not q:
        return False
    # The shot type answers searches like "talking head", "selfie", "close-up".
    shot = [norm(w) for w in re.findall(r"\w+", (cap.get("shot") or "").lower()) if w not in STOP]
    if shot and set(q) <= set(shot):
        return True
    verbs = [w for w in q if w in VERBS]
    rest = [w for w in q if w not in VERBS]
    every = _cached(cap, "_every", lambda: {norm(w) for w in re.findall(r"\w+", caption_text(cap).lower())})
    actions = [a for a in (cap.get("actions") or []) if isinstance(a, str)]
    if "talking head" in (cap.get("shot") or "").lower():
        actions.append("talking to camera")
    # With a target in the search ("by the window"), only outward particles may stay unnamed:
    # "looking out" fits, "looking down/away" doesn't.
    loose = PARTICLES if not rest or set(verbs) & {"lie", "sit", "stand"} else OUTWARD
    if verbs:
        for a in actions:
            aw = [norm(w) for w in re.findall(r"\w+", a.lower()) if w not in STOP and w not in loose]
            if all(v in aw for v in verbs) and set(aw) <= set(q) | VERBS:
                if set(rest) <= every:
                    return True
        return False
    items = [cap.get("shot"), cap.get("place"), *actions, *(cap.get("objects") or []), *(cap.get("keywords") or [])]
    for it in _cached(cap, "_items", lambda: [{norm(w) for w in re.findall(r"\w+", it.lower())}
                                               for it in items if isinstance(it, str)]):
        if set(q) <= it:
            return True
    toks = _cached(cap, "_toks", lambda: [norm(w) for w in re.findall(r"\w+", (cap.get("description") or "").lower())])
    pos = [i for i, t in enumerate(toks) if t in set(q)]
    for i in pos:  # all words within 6 words of each other
        if set(q) <= set(toks[i:i + 6]):
            return True
    return False


_WORDS = {}  # (id of a description, kind) -> its word list; cleared on reload


def _cached(cap, key, make):
    """Word lists derived from a description, worked out once per load instead of per search.
    Kept beside the descriptions, not in them: those go out as JSON."""
    k = (id(cap), key)
    hit = _WORDS.get(k)
    if hit is None or hit[0] is not cap:  # holding cap keeps its id from being reused
        hit = _WORDS[k] = (cap, make())
    return hit[1]


def stem(w):
    for suf in ("ing", "es", "s"):
        if len(w) > len(suf) + 2 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def words(text):
    return set(re.findall(r"\w+", text.lower()))


SONG_DASH = re.compile(r"\s+[-–—]\s+")


def song_parts(tag: str):
    """A keyword written "Song title - Artist" (or the other way round) -> [title, artist], else None."""
    parts = SONG_DASH.split(tag.strip(), maxsplit=1)
    return parts if len(parts) == 2 and all(p.strip() for p in parts) else None


def _plain(text: str) -> str:
    t = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", t))


def song_match(tag: str, text: str) -> bool:
    """A song keyword answers a search for its title or its artist alone, or the whole thing,
    with a small typo allowed ("wish you were here" ~ "Wish You Where Here - Pink Floyd")."""
    parts = song_parts(tag)
    q = _plain(text)
    if not parts or len(q) < 3:
        return False
    for p in [*parts, " ".join(parts), " ".join(reversed(parts))]:
        f = _plain(p)
        if q == f or (len(q) >= 6 and difflib.SequenceMatcher(None, q, f).ratio() >= 0.85):
            return True
    return False


def phrase_match(a, b):
    """Whole words, either way round: "cat" ~ "cat on the bed", but not "location"."""
    wa, wb = words(a), words(b)
    return bool(wa) and bool(wb) and (wa <= wb or wb <= wa)


# Sony writes model codes; people say "a6700". Code -> names that also match.
CAMERA_ALIASES = {
    "ILCE-6700": ["a6700"], "ILCE-6600": ["a6600"], "ILCE-6400": ["a6400"],
    "ILCE-7M3": ["a7 iii", "a7iii", "a7m3"], "ILCE-7M4": ["a7 iv", "a7iv", "a7m4"],
    "ILCE-7SM3": ["a7s iii", "a7siii", "a7sm3"], "ILCE-7CM2": ["a7c ii", "a7cii"],
    "ILME-FX3": ["fx3"], "ILME-FX30": ["fx30"], "ZV-E10": ["zv-e10"],
}
KNOWN_MAKES = re.compile(r"\b(dji|gopro|insta360|iphone|apple|canon|nikon|fujifilm|panasonic|"
                         r"blackmagic|sony|samsung|pixel)\b", re.I)
IN_FOLDER = re.compile(r'\bin:("[^"]+"|\S+)', re.I)
AMBIGUOUS_BRANDS = {"apple", "pixel", "canon"}
FAVORITES = re.compile(r"\b(favorites?|favourites?|favoris?|faves?)\b|[♥★⭐]", re.I)


# Filters the phone sends next to the typed words (/api/search?q=&camera=&from=&to=&fav=&folder=&year=&len=).
SHORT, LONG = 30, 300  # len=short: under 30 s; len=long: over 5 min


def search_filters(qs: dict) -> dict:
    """The explicit filters of a /api/search request (parse_qs dict), unknown or bad values left out.
    Dates: from/to (YYYY-MM-DD, either end may be open) or date=<words> read like a typed date."""
    one = lambda k: (qs.get(k) or [""])[0].strip()
    f = {}
    cams = [c.strip() for v in qs.get("camera", []) for c in v.split(",") if c.strip()]
    if cams:
        f["cameras"] = cams
    lo, hi = one("from"), one("to")
    try:
        if lo or hi:
            a = date.fromisoformat(lo) if lo else date(1900, 1, 1)
            b = date.fromisoformat(hi) if hi else date(2999, 12, 31)
            f["dates"] = (min(a, b), max(a, b))
    except ValueError:
        pass
    if "dates" not in f and one("date"):
        _, rng, _ = dates.parse(one("date"))
        if rng is not None:
            f["dates"] = rng
    if one("fav").lower() in ("1", "true", "yes"):
        f["favorites"] = True
    if one("folder"):
        f["folder"] = one("folder")
    if one("year").isdigit():
        f["year"] = int(one("year"))
    if one("len") in ("short", "long"):
        f["length"] = one("len")
    if one("live").lower() in ("1", "true", "yes"):
        f["live"] = True  # include Live Photo videos (hidden otherwise)
    if one("hidden").lower() in ("1", "true", "yes"):
        f["hidden"] = True  # include what a hide rule keeps out (vf.hidden)
    if one("order") == "date":
        f["newest"] = True  # newest first instead of best match first (each group on its own)
    return f


def newest_first(res: dict):
    """order=date: each group of a search answer newest first (the groups keep their order, so
    clips that only look similar still come after the ones that match)."""
    by_date = lambda r: r.get("date") or ""
    res["results"] = sorted(res.get("results") or [], key=by_date, reverse=True)
    res["maybe"] = sorted(res.get("maybe") or [], key=by_date, reverse=True)


def date_label(rng) -> str:
    if rng is None:
        return ""
    if rng[0] == "day":
        return f"every {date(2000, rng[1], rng[2]):%b %-d}"
    if rng[0] == "yearly":
        return f"every year, {date(2000, *rng[1]):%b %-d} – {date(2000, *rng[2]):%b %-d}"
    a, b = rng
    if a.year <= 1900:
        return f"until {b:%b %-d, %Y}"
    if b.year >= 2999:
        return f"since {a:%b %-d, %Y}"
    return dates._label(a, b)


def length_ok(duration, length) -> bool:
    if length is None:
        return True
    d = duration or 0
    return d < SHORT if length == "short" else d > LONG


def load_library(old=None, busy=None, sources=None, walk=True, pull=True) -> "Library":
    """The library from each folder's saved part, re-reading only the folder indexes that changed
    (a few seconds each; reading all ~180 takes minutes). On a reload, `old` (the library in use)
    lends its unchanged folders, so the new one costs little more memory than its vectors.

    While an analysis is writing to the indexes (`busy`, worked out when None), a folder that
    changed keeps its saved part for now: its stem is in lib.stale and the watcher refreshes it.
    walk=False (the start): the folders known from last time, without listing the whole NAS; the
    watcher looks for new folders soon after (lib.walked)."""
    t0 = time.time()
    if sources is None:
        sources = Library.folder_indexes(walk, pull)
    t1 = time.time()
    # Millions of small objects come in at once: the garbage collector's passes over them would
    # triple the time (nothing here makes cycles).
    was = gc.isenabled()
    gc.disable()
    try:
        got, stale = parts.gather(sources, old=old, busy=busy, skip_unsaved=busy is True)
        if len(got) < len(sources):  # left out until the refresh after the start
            have = {p["stem"] for p in got}
            sources = [s for s in sources if s[0].stem in have]
        lib = Library(sources, got)
    finally:
        if was:
            gc.enable()
    lib.stale, lib.walked = stale, walk
    if walk:  # a folder missing from a quick list isn't gone
        parts.prune([local.stem for local, _ in sources])
    print(f"Video Finder: {len(sources)} folders found in {t1 - t0:.1f}s, library assembled in {time.time() - t1:.1f}s",
          flush=True)
    return lib


class Library:
    def __init__(self, sources=None, got=None):
        """Assembled from one part per folder (vf.parts), in folder order; built from the indexes
        when not given (nothing saved)."""
        self.sources = sources if sources is not None else self.folder_indexes()  # to notice changes
        if got is None:
            got = [{**parts.build(local, folder), "key": None} for local, folder in self.sources]
        self.dbs = {local.stem: local for local, _ in self.sources}  # cache file stem -> local path, for thumbnails
        self.thumb_luts = {}  # clip id -> LUT its thumbnails still need (DJI log)
        self.clips, self.face_rows = [], []
        nrows = sum(len(c["frames"]) for p in got for c in p["clips"])
        self.vectors = np.zeros((nrows, 1152), np.float32)
        self.sound_vectors = np.zeros((nrows, 512), np.float32)
        self.clip_vecs = np.zeros((sum(len(p["clips"]) for p in got), 1152), np.float32)
        # Apple sound tag -> (rows, confidence), for the tags that occur at all. Sparse: dense it
        # was 200 MB, and twice that during a reload.
        sound_rows = {}
        self.parts = {}  # stem -> where its part sits here, to lend it to the next reload
        face_embs, r0 = [], 0
        for p in got:
            c0, n = len(self.clips), len(p["pics"])
            self.clips += p["clips"]
            self.thumb_luts.update(p["thumb_luts"])
            self.vectors[r0:r0 + n] = p["pics"]  # float16 -> float32: exact
            self.sound_vectors[r0:r0 + n] = p["snds"]
            self.clip_vecs[c0:c0 + len(p["clips"])] = p["clip_vecs"]
            for k, (rows, vals) in p["sound_rows"].items():
                sound_rows.setdefault(k, ([], []))
                sound_rows[k][0].append(rows + r0)
                sound_rows[k][1].append(vals)
            self.face_rows += [(ci + c0, *rest) for ci, *rest in p["face_rows"]]
            face_embs.append(p["face_emb"])
            self.parts[p["stem"]] = {"key": p["key"], "local": p["local"], "folder": p["folder"],
                                     "c0": c0, "nclips": len(p["clips"]), "r0": r0, "nrows": n,
                                     "f0": len(self.face_rows) - len(p["face_rows"]), "nfaces": len(p["face_rows"]),
                                     "sound_rows": p["sound_rows"]}
            r0 += n
        # Clips that say nothing about when (no metadata, a clock never set): their folder's day
        # ("2019-05-12"), so they still sort, show a date and answer date searches.
        for c in self.clips:
            if not c.get("date") and (d := photolib.folder_date(c["folder"])):
                c["date"], c["day"], c["dateGuessed"] = d, date.fromisoformat(d[:10]), True
        self.sound_rows = {k: (np.concatenate(i), np.concatenate(v)) for k, (i, v) in sound_rows.items()}
        self.face_emb = np.concatenate(face_embs) if face_embs else np.zeros((0, 512), np.float16)
        self.people_stamp = None
        # Row i of vectors -> (clip index, frame index)
        self.rows = [(ci, fi) for ci, c in enumerate(self.clips) for fi in range(len(c["frames"]))]
        self.row_clip = np.array([r[0] for r in self.rows], dtype=int)
        self.row_index = np.searchsorted(self.row_clip, np.arange(len(self.clips)))  # clip -> first row
        self.sound_names = [n for n in (ROOT / "vf" / "sound_labels.txt").read_text().split()
                            if n not in UNRELIABLE_SOUNDS]
        self.sound_name_vecs = parts.sound_name_vecs(self.sound_names)
        # What was said (vf.transcripts), by clip id: few, small, read straight from the indexes.
        saved = transcripts.load_all(self.sources)
        self.transcripts = {c["id"]: saved[k] for c in self.clips
                            if (k := (c["id"].rsplit(":", 1)[0], c["name"])) in saved}
        self._spoken = {}  # clip id -> (transcript, its folded words, its topic words)
        self.apply_luts()

    def apply_luts(self):
        """Each clip's LUT from the current rules (luts/custom/luts.json): saved parts keep the
        choice made when they were built, and a rule can change since."""
        for c in self.clips:
            if "gamma" not in c:  # a part from before clips kept their gamma: keep what it says
                continue
            cam, g = c.get("camera"), c.get("gamma")
            c["lut"], c["frameLut"] = luts.for_clip(cam, g), luts.for_frames(cam, g)
            c["log"] = c["lut"] == luts.SONY
            if tl := luts.thumb_lut(cam, g):
                self.thumb_luts[c["id"]] = tl
            else:
                self.thumb_luts.pop(c["id"], None)

    def lut_cameras(self):
        """Each camera and log profile in the library: how many clips, and the LUT they get."""
        seen = {}
        for c in self.clips:
            k = (c.get("camera") or "", c.get("gamma") or "")
            if k not in seen:
                seen[k] = {"camera": k[0], "gamma": k[1], "clips": 0, "lut": c.get("lut"),
                           "builtin": luts.builtin(*k), "baked": luts.baked(*k)}
            seen[k]["clips"] += 1
        return sorted(seen.values(), key=lambda x: (x["camera"].lower(), x["gamma"].lower()))

    def set_transcript(self, cid, t):
        """A transcript saved, corrected or summarized: search uses it at once, no reload."""
        self.transcripts[cid] = t
        self._spoken.pop(cid, None)

    def spoken_layer(self, cid):
        """(words with their times, topic words) of a clip's transcript, worked out once per version."""
        t = self.transcripts.get(cid)
        hit = self._spoken.get(cid)
        if hit is None or hit[0] is not t:
            hit = self._spoken[cid] = (t, transcripts.tokens(t), transcripts.topic_index(t))
        return hit[1], hit[2]

    def spoken_hits(self, text, keep, mode):
        """[(clip index, {"score", "t", "line"})] of clips whose spoken layer answers `text`, best first."""
        where = self.__dict__.setdefault("_where", {c["id"]: ci for ci, c in enumerate(self.clips)})
        out = []
        for cid in list(self.transcripts):
            ci = where.get(cid)
            if ci is None or not keep[ci]:
                continue
            h = transcripts.match(*self.spoken_layer(cid), text, mode)
            if h:
                out.append((ci, h))
        return sorted(out, key=lambda x: -x[1]["score"])

    def speaker_hits(self, name, topic, keep):
        """Results for what one named speaker says (transcripts cut to their lines; few, so on the fly)."""
        out = []
        for cid, t in list(self.transcripts.items()):
            ci = self.__dict__.setdefault("_where", {c["id"]: i for i, c in enumerate(self.clips)}).get(cid)
            mine = transcripts.lines_of(t, name) if ci is not None and keep[ci] else None
            if not mine:
                continue
            h = transcripts.match(transcripts.tokens(mine), transcripts.topic_index(mine), topic, "about")
            if h:
                c = self.clips[ci]
                f = min(c["frames"], key=lambda f: abs(f["t"] - h["t"])) if c["frames"] else {}
                said = mine["segments"][h["line"]]["text"] if h["line"] is not None else ""
                out.append((h["score"], {**self.summary(ci, [{**f, "t": round(h["t"], 2), "why": ["said"], "said": said}]),
                                         "said": said, "group": "said"}))
        return [r for _, r in sorted(out, key=lambda x: -x[0])]

    def spoken_result(self, ci, h):
        """A search result starting where it's said, with the line that says it (or the summary)."""
        c = self.clips[ci]
        t = self.transcripts[c["id"]]
        f = min(c["frames"], key=lambda f: abs(f["t"] - h["t"])) if c["frames"] else {}
        said = t["segments"][h["line"]]["text"] if h["line"] is not None else (t.get("summary") or {}).get("text", "")
        return {**self.summary(ci, [{**f, "t": round(h["t"], 2), "why": ["said"], "said": said}]), "said": said}

    def part_data(self, stem):
        """One folder's part, from this library (its clips are shared, its vectors copied)."""
        m = self.parts[stem]
        c0, r0, f0 = m["c0"], m["r0"], m["f0"]
        return {"stem": stem, "local": m["local"], "folder": m["folder"], "key": m["key"],
                "clips": self.clips[c0:c0 + m["nclips"]],
                "thumb_luts": {c["id"]: self.thumb_luts[c["id"]] for c in self.clips[c0:c0 + m["nclips"]]
                               if c["id"] in self.thumb_luts},
                "pics": self.vectors[r0:r0 + m["nrows"]], "snds": self.sound_vectors[r0:r0 + m["nrows"]],
                "clip_vecs": self.clip_vecs[c0:c0 + m["nclips"]], "sound_rows": m["sound_rows"],
                "face_rows": [(ci - c0, *rest) for ci, *rest in self.face_rows[f0:f0 + m["nfaces"]]],
                "face_emb": self.face_emb[f0:f0 + m["nfaces"]]}

    @staticmethod
    def folder_indexes(walk=True, pull=True):
        """(local cache copy, footage folder) for every indexed folder under the saved roots.

        Fresh copies are pulled from the NAS; if a root isn't mounted, the last cached copies
        of its folders are used, so search still works offline. walk=False: only the folders
        indexed last time (listing the NAS takes 20 s or more while it's busy), unless a root
        has none. pull=False (the start): those folders' local copies as they are, without asking
        the NAS about each (10 s for 400 folders); the watcher catches up a few seconds later.
        Pulls run in parallel: each is a round trip to the NAS.
        """
        roots = json.loads(ROOTS.read_text()) if ROOTS.exists() else []
        markers = [(m, m.read_text()) for m in store.CACHE.glob("*.db.folder")]
        seen = {}
        for root in roots:
            mine = [(m, f) for m, f in markers if (f == root or f.startswith(root.rstrip("/") + "/"))
                    and not store.is_proxy(f[len(root):])]
            if not walk and not pull and markers and not mine:
                continue  # nothing indexed there last time: the watcher's walk looks soon after
            if mine and not walk and not pull:
                for marker, folder in mine:
                    local = store.CACHE / marker.name.removesuffix(".folder")
                    if local.exists():
                        seen[local] = folder
            elif os.path.isdir(root) and not walk and mine:
                seen.update(Library._pull_all([f for _, f in mine]))
            elif os.path.isdir(root):
                found = []
                for dirpath, dirnames, files in naswalk.walk(root):
                    dirnames[:] = [d for d in dirnames if not store.skip_dir(d)]
                    if store.DB_NAME in files:
                        found.append(dirpath)
                seen.update(Library._pull_all(found))
            else:
                for marker, folder in mine:
                    seen[store.CACHE / marker.name.removesuffix(".folder")] = folder
        return sorted(seen.items(), key=lambda kv: kv[1])

    @staticmethod
    def _pull_all(folders):
        return store.pull_all(folders)

    def summary(self, ci, frames):
        c = self.clips[ci]
        return {"id": c["id"], "name": c["name"], "path": c["path"], "log": c["log"], "lut": c["lut"],
                "preview": c["preview"], "light": c["light"], "lens360": c.get("lens360"),
                "date": c["date"], "duration": c["duration"], "camera": c["camera"],
                "favorite": c["favorite"], "frames": frames, "aspect": self.aspect(ci)}

    def aspect(self, ci):
        """Width / height as the clip shows (vertical phone clips < 1), for the apps' justified
        grids. Read from its first thumbnail's header once, then remembered."""
        cache = self.__dict__.setdefault("_aspects", {})
        if ci not in cache:
            c = self.clips[ci]
            a = 16 / 9  # 360 clips show as a 16:9 look-around view
            if not c.get("preview") and c["frames"]:
                try:
                    from PIL import Image
                    _, stem, cid, idx = unquote(c["frames"][0]["thumb"]).rsplit("/", 3)
                    row = thumb_db(self.dbs[stem]).execute(
                        "SELECT thumb FROM frames WHERE clip_id=? AND idx=?", (int(cid), int(idx))).fetchone()
                    w, h = Image.open(io.BytesIO(row[0])).size
                    a = w / h
                except Exception:
                    pass
            cache[ci] = round(a, 3)
        return cache[ci]

    def details(self, ci):
        """Everything the detail page shows: found keywords (picture + sound), yours, favorite."""
        c = self.clips[ci]
        seen, heard = Counter(), Counter()
        for f in c["frames"]:
            seen.update(f["labels"])
            heard.update(k for k, v in f["sounds"].items()
                         if k != "speech" and k not in UNRELIABLE_SOUNDS and v >= SOUND_MIN)
        n = max(len(c["frames"]), 1)
        # Keep tags seen in enough of the clip; Apple's taxonomy repeats parents ("vehicle" for "car").
        found = [k.replace("_", " ") for k, m in seen.most_common(14) if m / n >= 0.15 and k not in GENERIC]
        sounds = [k.replace("_", " ") for k, m in heard.most_common(8)]
        # Found keywords you said were wrong stay hidden.
        found = [k for k in found if not any(phrase_match(x, k) for x in c["not"])]
        sounds = [k for k in sounds if not any(phrase_match(x, k) for x in c["not"])]
        # Written descriptions (Qwen) beat Apple's object labels when there are some.
        described = described_keywords(c["captions"])
        if described:
            found = described
        found = [k for k in found if not any(phrase_match(x, k) for x in c["not"])]
        out = {k: v for k, v in c.items() if k not in ("day", "frames", "captions")}
        desc = [x.get("description", "") for x in c["captions"] if x.get("description")]
        acts = [a for a in described_actions(c["captions"]) if not any(phrase_match(x, a) for x in c["not"])]
        return {**out, "keywords": found, "sounds": sounds, "actions": acts,
                "description": desc[0] if desc else "", "place": place(c["folder"]),
                "synced": self.synced_start(ci) is not None, "transcribed": c["id"] in self.transcripts,
                **self.spoken_details(c["id"])}

    def spoken_details(self, cid):
        """The spoken layer on the clip page / for Claude: the summary and its topics."""
        s = transcripts.summary_of(self.transcripts.get(cid))
        return {"summary": s["text"], "topics": s["tags"], "summaryStale": s["stale"]} if s else {}

    def sync_of(self, shoot):
        """The shoot's camera sync (vf.sync), re-read when the file changes."""
        p = Path(shoot) / camsync.SYNC_NAME
        try:
            m = p.stat().st_mtime
        except OSError:
            return {}
        cache = self.__dict__.setdefault("_sync", {})
        if cache.get(shoot, (None,))[0] != m:
            cache[shoot] = (m, camsync.read(Path(shoot)))
        return cache[shoot][1]

    def synced_start(self, ci):
        c = self.clips[ci]
        rel = os.path.relpath(c["path"], c["shoot"])
        v = self.sync_of(c["shoot"]).get("clips", {}).get(rel)
        return v["start"] if v else None

    def same_moment(self, ci, t):
        """Every synced clip of the shoot that was recording at this moment, at its own time."""
        start = self.synced_start(ci)
        if start is None:
            return []
        at = start + t
        out = []
        for j, c in enumerate(self.clips):
            if c["shoot"] != self.clips[ci]["shoot"]:
                continue
            s = self.synced_start(j)
            if s is not None and s <= at <= s + (c["duration"] or 0):
                f = min(c["frames"], key=lambda f: abs(f["t"] - (at - s)))
                out.append({**self.summary(j, [{**f, "t": round(at - s, 2)}]), "same": j == ci})
        out.sort(key=lambda x: (not x["same"], x["camera"] or ""))
        return out

    def timeline(self, shoot):
        """Every clip of a shoot on one time axis, one track per camera: synced clips where the
        sync put them, the others by their own camera clock (marked unsynced)."""
        sync = self.sync_of(shoot)
        offsets = sync.get("cameras", {})
        placed = sync.get("clips", {})
        clips, cams = [], {}
        for ci, c in enumerate(self.clips):
            if c["shoot"] != shoot or not c["date"]:
                continue
            cam = camsync.camera_of({"camera": c["camera"], "rel": os.path.relpath(c["path"], shoot)})
            rel = os.path.relpath(c["path"], shoot)
            own = camsync.epoch(c["date"])
            if own is None:
                continue
            at = placed.get(rel)
            start = at["start"] if at else own + offsets.get(cam, 0.0)
            f = c["frames"][len(c["frames"]) // 2] if c["frames"] else None
            clips.append({**self.summary(ci, [f] if f else []), "track": cam, "start": start,
                          "duration": c["duration"] or 0, "synced": bool(at) or cam in offsets,
                          "how": at["how"] if at else ("clock" if cam in offsets else "unsynced")})
            cams[cam] = cams.get(cam, 0) + 1
        tracks = [{"name": k, "clips": n, "offset": offsets.get(k), "synced": k in offsets}
                  for k, n in sorted(cams.items(), key=lambda kv: (kv[0] not in offsets, -kv[1]))]
        return {"shoot": shoot, "name": Path(shoot).name, "reference": sync.get("reference"),
                "tracks": tracks, "clips": sorted(clips, key=lambda x: x["start"])}

    def sync_clues(self, ci, camera, max_hours=3):
        """Rare things both `camera` and the synced cameras describe (a banana, a statue, a high five),
        matched by meaning, with when each camera shows them. Each shared thing hints at a clock gap
        for `camera`: the times in the two cameras, minus each other. Gaps near whole hours first."""
        shoot = self.clips[ci]["shoot"]
        sync = self.sync_of(shoot)
        placed = {k: v["start"] for k, v in sync.get("clips", {}).items()}
        mine, others = {}, {}  # word -> [(time on that camera's clock / shared time, clip index, t)]
        for j, c in enumerate(self.clips):
            if c["shoot"] != shoot or not c["date"]:
                continue
            rel = os.path.relpath(c["path"], shoot)
            cam = camsync.camera_of({"camera": c["camera"], "rel": rel})
            if cam == camera:
                base, into = camsync.epoch(c["date"]), mine
            elif rel in placed:
                base, into = placed[rel], others
            else:
                continue
            for cap in c["captions"]:
                t = (cap.get("t0", 0) + cap.get("t1", 0)) / 2
                for w in cap.get("keywords", []) + cap.get("actions", []):
                    if isinstance(w, str) and w.strip() and not camsync.FILLER.search(w.lower()):
                        into.setdefault(w.lower().strip(), []).append((base + t, j, t))
        # Group words by meaning first ("autumn tree", "fall colors", "leafy trees" are one idea), then
        # keep the ideas that are rare in the whole shoot: one shows up in a few clips at most (a
        # banana, standing on a deck); a whole day of autumn trees says nothing.
        words = sorted(set(mine) | set(others))
        if not words:
            return None
        vec = model.embed_text(words)
        group = [-1] * len(words)
        heads = []
        for i in np.argsort([-len(mine.get(w, [])) - len(others.get(w, [])) for w in words]):
            sims = [float(vec[i] @ vec[h]) for h in heads]
            k = int(np.argmax(sims)) if sims else -1
            if k >= 0 and sims[k] >= 0.82:
                group[i] = k
            else:
                group[i] = len(heads)
                heads.append(i)
        idea = {w: group[i] for i, w in enumerate(words)}
        name = {g: words[h] for g, h in enumerate(heads)}
        clips_in = {}
        for side in (mine, others):
            for w, occ in side.items():
                clips_in.setdefault(idea[w], set()).update(j for _, j, _ in occ)
        rare = {g for g, cl in clips_in.items() if len(cl) <= 4}
        per_side = lambda side: {g: [o for w, occ in side.items() if idea[w] == g for o in occ] for g in rare}
        m_ideas, o_ideas = per_side(mine), per_side(others)
        out = []
        for g in rare:
            if not m_ideas[g] or not o_ideas[g]:
                continue
            for tm, jm, tmi in m_ideas[g]:
                for to, jo, toi in o_ideas[g]:
                    gap = to - tm  # shared time - this camera's clock
                    hours = round(gap / 3600)
                    if abs(hours) <= max_hours:
                        out.append({"idea": name[g], "words": sorted(w for w in words if idea[w] == g)[:6],
                                    "gap": round(gap), "near_hours": hours, "off_hours": round(gap - hours * 3600),
                                    "mine_clip": self.clips[jm]["id"], "mine_name": self.clips[jm]["name"], "mine_t": round(tmi, 1),
                                    "other_clip": self.clips[jo]["id"], "other_name": self.clips[jo]["name"], "other_t": round(toi, 1),
                                    "rarity": 1.0 / (len(m_ideas[g]) * len(o_ideas[g]))})
        # Each clue votes for the whole-hour gap it lands near (a description spans a stretch of the
        # clip, so within 3 min); the gap with the most votes leads, its clues first.
        votes = {}
        for x in out:
            if abs(x["off_hours"]) <= 180:
                votes[x["near_hours"]] = votes.get(x["near_hours"], 0) + x["rarity"]
        lead = max(votes, key=votes.get) if votes else None
        out.sort(key=lambda x: (not (x["near_hours"] == lead and abs(x["off_hours"]) <= 180), -x["rarity"], abs(x["off_hours"])))
        return {"votes": {f"{k:+d} h": round(v, 2) for k, v in sorted(votes.items(), key=lambda kv: -kv[1])},
                "clues": out[:25]}

    def similar(self, ci, n=16):
        """Clips that really look alike, the same folder (same shoot) first.

        Frame by frame, both ways: the best half of this clip's frames must have a close frame
        in the other clip AND the other way round, so long clips with lots of variety don't
        match everything. Only clips clearly above this clip's typical similarity are kept.
        """
        mine = np.where(self.row_clip == ci)[0]
        S = self.vectors[mine] @ self.vectors.T          # this clip's frames x all frames
        starts = np.searchsorted(self.row_clip, np.arange(len(self.clips)))
        ends = np.append(starts[1:], len(self.row_clip))

        def best_half(v):
            v = np.sort(v)
            return float(v[-max(1, len(v) // 2):].mean())

        sims = np.full(len(self.clips), -1.0)
        for j in range(len(self.clips)):
            if j == ci or ends[j] <= starts[j]:
                continue
            block = S[:, starts[j]:ends[j]]
            sims[j] = (best_half(block.max(axis=1)) + best_half(block.max(axis=0))) / 2
        valid = sims[sims > -1]
        if not len(valid):
            return []
        cutoff = max(SIMILAR_MIN, float(np.median(valid)) + SIMILAR_ABOVE)
        order = [int(j) for j in np.argsort(-sims) if sims[j] >= cutoff]
        folder = self.clips[ci]["folder"]
        picks = ([j for j in order if self.clips[j]["folder"] == folder]
                 + [j for j in order if self.clips[j]["folder"] != folder])[:n]
        return [self.summary(j, [self.clips[j]["frames"][len(self.clips[j]["frames"]) // 2]]) for j in picks]

    def set_user(self, cid, tags=None, favorite=None, nots=None):
        ci = next(i for i, c in enumerate(self.clips) if c["id"] == cid)
        c = self.clips[ci]
        if tags is not None:
            c["tags"] = sorted({t.strip() for t in tags if t.strip()}, key=str.lower)
        if favorite is not None:
            c["favorite"] = bool(favorite)
        if nots is not None:
            c["not"] = sorted({t.strip() for t in nots if t.strip()}, key=str.lower)
        store.update_user(Path(c["folder"]), c["name"], tags=c["tags"], favorite=c["favorite"], **{"not": c["not"]})
        return self.details(ci)

    def reject(self, cid, text, dry=True):
        """"Not accurate" for a search: what would change (dry), or do it.

        Your keywords that match the search are removed, found keywords that match are
        hidden, and the clip stops showing up for that search.
        """
        ci = next(i for i, c in enumerate(self.clips) if c["id"] == cid)
        c, d = self.clips[ci], self.details(ci)
        text = SOUND_ONLY.sub("", text).strip()
        out = {"name": c["name"], "search": text,
               "removeTags": [t for t in c["tags"] if phrase_match(t, text)],
               "hideFound": [k for k in d["keywords"] + d["sounds"] if phrase_match(k, text)]}
        if not dry and text:
            self.set_user(cid, tags=[t for t in c["tags"] if t not in out["removeTags"]],
                          nots=c["not"] + [text])
        return out

    def name_filter(self, q):
        """File names: "C0001", "0001", "DJI_0001", "20250101_C0002.MP4" -> those clips.
        Only words with a digit and 4+ characters, and not a bare year (that's a date)."""
        found, rest = None, []
        for w in re.findall(r"\S+", q):
            key = w.lower().rsplit(".", 1)[0] if "." in w else w.lower()
            if len(key) >= 4 and any(ch.isdigit() for ch in key) and not re.fullmatch(r"(19|20)\d\d", key):
                hits = {i for i, c in enumerate(self.clips) if key in c["name"].lower()}
                if hits:
                    found = hits if found is None else found | hits
                    continue
            rest.append(w)
        return found, " ".join(rest)

    def folder_filter(self, text):
        """Words from a folder's name ("update", "summer update", "lake trip") -> that
        folder's clips, plus the search with those words taken out. Dates, numbers and short
        words in folder names ("2025-06-04", "de", "the") don't count."""
        q = words(text)
        if not q:
            return None, text
        matched, used = set(), set()
        for c in self.clips:
            folder = c["folder"]
            name = _cached(c, "folder", lambda: {w for part in folder_parts(c) for w in words(part.replace("-", " ").replace("_", " "))
                                                 if len(w) >= 4 and not w.isdigit()})
            hit = q & name
            if hit:
                matched.add(folder)
                used |= hit
        if not matched:
            return None, text
        # Every word of the search that's in a matched folder's name is part of the name
        # ("day in the life": day, in, the, life), not something to look for in the picture.
        names = {w for c in self.clips if c["folder"] in matched
                 for part in folder_parts(c) for w in words(part.replace("-", " ").replace("_", " "))}
        rest = " ".join(w for w in re.findall(r"\S+", text) if words(w).isdisjoint(used | names))
        return matched, rest

    def camera_filter(self, q):
        """Camera names in the search ("ZV-E1", "zve1", "sony", "iphone 15 pro") -> which
        clips to keep, plus the search with the name taken out. Spelling of dashes/spaces
        doesn't matter. The model wins over the brand ("sony zv-e1" = that model)."""
        names = sorted({c["camera"] for c in self.clips if c["camera"]}, key=len, reverse=True)
        def loose(text):  # "ZV-E1" -> z[\s_-]*v[\s_-]*e[\s_-]*1
            chars = [re.escape(ch) for ch in text.lower() if ch.isalnum()]
            return r"(?<![a-z0-9])" + r"[\s_\-]*".join(chars) + r"(?![a-z0-9])" if chars else None
        for full in names:
            make, _, model = full.partition(" ")
            for variant in (full, model, *CAMERA_ALIASES.get(model.upper(), [])):
                rx = loose(variant)
                if rx and (m := re.search(rx, q.lower())):
                    return {full}, (q[:m.start()] + " " + q[m.end():]).strip()
        # A brand you have no indexed footage from still filters (to nothing), so "dji cycling"
        # doesn't fall back to cycling shots from another camera.
        known = KNOWN_MAKES.search(q)
        # "apple picking", "pixel art": everyday words, not cameras, unless that's all there is.
        others = [w for w in re.findall(r"\w+", q.lower()) if w not in AMBIGUOUS_BRANDS]
        if known and known.group(1).lower() in AMBIGUOUS_BRANDS and others:
            known = None
        if known and not any(known.group(1).lower() in n.lower() for n in names):
            return set(), (q[:known.start()] + " " + q[known.end():]).strip()
        makes = {n.split(" ")[0] for n in names}
        for make in makes:
            if make.lower() in AMBIGUOUS_BRANDS and others:
                continue
            rx = loose(make)
            if rx and (m := re.search(rx, q.lower())):
                return {n for n in names if n.split(" ")[0] == make}, (q[:m.start()] + " " + q[m.end():]).strip()
        # A brand inside the name ("iphone" in "Apple iPhone 15 Pro", "osmo" in "DJI Osmo Nano").
        if known:
            brand = known.group(1).lower()
            return {n for n in names if brand in n.lower()}, (q[:known.start()] + " " + q[known.end():]).strip()
        return None, q

    def sound_labels_for(self, text):
        """Apple sound names that mean what was typed ("keyboard clicking" -> typing...)."""
        sims = self.sound_name_vecs @ audio.embed_text([f"the sound of {text}"])[0]
        top = sims.max()
        if top < LABEL_MATCH:
            return []
        return [self.sound_names[i] for i in np.argsort(-sims)[:4] if sims[i] >= max(LABEL_MATCH, top - 0.08)]

    def named_folders(self, name):
        """Folders with this name in their path from the shoot down ("in:2025-06-04-park-day")."""
        name = name.lower()
        return {c["folder"] for c in self.clips if name in (x.lower() for x in folder_parts(c))}

    def search(self, q: str, filters: dict | None = None):
        """`filters` (search_filters): explicit choices that hold on top of what the words say,
        so they also work with no words at all."""
        f = filters or {}
        favs_only = bool(FAVORITES.search(q))
        q2 = re.sub(r"\s+", " ", FAVORITES.sub(" ", q)).strip() if favs_only else q
        favs_only = favs_only or bool(f.get("favorites"))
        # "on va au garage" in quotes, or says/dit …: only what's said in the clips (transcripts).
        who = transcripts.speaker_query(q2)  # "where Max talks about …"
        spoken, q2, spoken_mode = transcripts.spoken_query(q2)
        # in:<folder name> = exactly that folder (the clip page's "Same folder" button).
        exact = None
        if (m := IN_FOLDER.search(q2)):
            exact = self.named_folders(m.group(1).strip('"'))
            q2 = (q2[:m.start()] + " " + q2[m.end():]).strip()
        if f.get("folder"):
            chosen = self.named_folders(f["folder"])
            exact = chosen if exact is None else exact & chosen
        cams_chosen = set(f["cameras"]) if f.get("cameras") else None
        rng2 = f.get("dates")
        year = (date(f["year"], 1, 1), date(f["year"], 12, 31)) if f.get("year") else None
        length = f.get("length")
        show_live = bool(f.get("live"))
        # "drone", "360", "dad cam": that kind of camera only. Before names ("Cam" can be a name).
        kinds, q2 = knowledge.kind_filter(q2)
        named, q2 = self.name_filter(q2)
        found, q2 = facelib.person_filter(self, q2)  # "Alex at the beach": clips Alex is in
        if found is not None:
            named = facelib.clips_with(found) & (named if named is not None else set(range(len(self.clips))))
        before_cam = q2
        cameras, q2 = self.camera_filter(q2)
        text, rng, label = dates.parse(q2)
        near, text, near_label = places.near_filter(text)  # "near Quebec City": footage shot there (GPS or maybe)
        before_folder = text
        folders, text_after = self.folder_filter(text) if exact is None else (None, text)
        if folders is not None:
            text = text_after
        # Hard filters (precise asks): dates, favorites, in:folder, file names.
        keep = np.array([in_dates(c["day"], rng) and in_dates(c["day"], rng2) and in_dates(c["day"], year) and (not favs_only or c["favorite"])
                         and (exact is None or c["folder"] in exact)
                         and (cams_chosen is None or c["camera"] in cams_chosen)
                         and length_ok(c["duration"], length)
                         # Live Photo videos stay out unless asked for, or looked up by name.
                         and (show_live or named is not None or not c.get("live"))
                         and (named is None or ci in named)
                         and (kinds is None or all(k(c) for k in kinds))
                         and (near is None or near(c["path"], c["camera"], c["date"]))
                         for ci, c in enumerate(self.clips)], dtype=bool)
        # Hidden (a camera on some days, vf.hidden): left out unless looked up by name.
        if named is None and not f.get("hidden"):
            for ci in media.hidden_refs(self, PHOTOS)[0]:
                keep[ci] = False
        if not label and (rng2 or year) is not None:
            label = date_label(rng2 or year)
        # Soft: a camera ("sony") or folder words ("day in the life") put those clips first, but
        # other clips that match the rest of the search, or mention the word, still show.
        has_meta = cameras is not None or folders is not None
        meta = np.array([(cameras is None or c["camera"] in cameras) and (folders is None or c["folder"] in folders)
                         for c in self.clips], dtype=bool) & has_meta
        meta_words = (words(before_cam) - words(q2)) | (words(before_folder) - words(text))
        meta_text = " ".join(sorted(meta_words))
        results, weak, sound_labels = [], [], []
        in_order = folders is not None or rng is not None or exact is not None or rng2 is not None or year is not None
        if who and any(transcripts.lines_of(t, who[0]) for t in self.transcripts.values()):
            # "where Max talks about the garage": only the lines of the voice the user named Max.
            hits = self.speaker_hits(*who, keep & meta if has_meta else keep)
            return {"query": q, "visual": "", "spoken": who[1], "speaker": who[0], "favorites": favs_only,
                    "people": [], "cameras": [], "dateLabel": label, "results": hits, "sounds": [], "maybe": []}
        if spoken is not None:
            # A camera / folder named next to the quote narrows it down.
            hits = self.spoken_hits(spoken, keep & meta if has_meta else keep, spoken_mode)
            return {"query": q, "visual": "", "spoken": spoken, "favorites": favs_only,
                    "people": [self.people_data["people"].get(p, {}).get("name") for k in found for p in k.split("|")] if found else [],
                    "cameras": sorted(cams_chosen if cams_chosen is not None and cameras is None else cameras or []),
                    "dateLabel": label, "results": [{**self.spoken_result(ci, h), "group": "said"} for ci, h in hits],
                    "sounds": [], "maybe": []}
        if has_meta and not text:
            # Just a camera / folder: all its clips first (shooting order for a folder)...
            for ci, c in sorted(enumerate(self.clips), key=lambda x: x[1]["date"] or "", reverse=not in_order):
                if keep[ci] and meta[ci]:
                    f = c["frames"]
                    results.append({**self.summary(ci, [{**f[len(f) // 2], "why": ["camera" if cameras is not None else "folder"]}] if f else []),
                                    "group": "match"})
            # ...then other clips whose picture or description mention the word ("sony" on a camera body).
            text = meta_text
            keep = keep & ~meta
        if text:
            sound_only = bool(SOUND_ONLY.match(text))
            text = SOUND_ONLY.sub("", text).strip() or text
            n = len(self.rows)
            # Picture: SigLIP's yes/no score (logit). A frame is a confident match if the
            # score is clearly high, or if it is lower but stands far above the rest of the
            # library (small objects in the frame, single words like "car", score low).
            L = np.full(n, -30.0) if sound_only or not n else self.match(text)
            p = 1 / (1 + np.exp(-L))
            z = (L - L.mean()) / (L.std() or 1)
            confident = (p >= MIN_MATCH) | ((z >= STAND_OUT) & (p >= MIN_STAND_OUT))
            # Strong matches all reach 1: the raw probability breaks the tie, clearest first.
            pic = np.where(confident, np.clip(0.4 + p / 0.08, 0.4, 1) + 0.05 * p, 0)
            # Sound: Apple heard a matching sound; CLAP orders those moments.
            sound_labels = self.sound_labels_for(text)
            snd = np.zeros(n)
            for k in sound_labels:
                if k in self.sound_rows:
                    rows, conf = self.sound_rows[k]
                    snd[rows] = np.maximum(snd[rows], conf)
            if snd.any():
                clap = self.sound_vectors @ audio.embed_text([f"the sound of {text}"])[0]
                snd = np.where(snd > 0, np.clip(snd + 0.5 * clap, 0, 1), 0)
            score = np.maximum(pic, snd) + 0.5 * np.minimum(pic, snd)  # both -> ranks higher
            # Your own keywords beat anything the models think; "not accurate" removes the clip.
            tagged = np.array([any(phrase_match(t, text) for t in c["tags"]) for c in self.clips], dtype=bool)
            # Songs you played ("Song Title - Artist"): their title or artist alone finds them, first.
            sung = np.array([any(song_match(t, text) for t in c["tags"]) if c["tags"] else False
                             for c in self.clips], dtype=bool)
            tagged |= sung
            keep &= np.array([not any(phrase_match(x, text) for x in c["not"]) for c in self.clips], dtype=bool)
            if tagged.any():
                score = np.where(tagged[self.row_clip], score + 2, score)
            if tagged.any():
                score = np.where(tagged[self.row_clip] & (score <= 0), 2.0, score)
            if sung.any():
                score = np.where(sung[self.row_clip], score + 1, score)
            if has_meta and meta.any():  # "sony cycling": Sony clips that match go first
                score = np.where(meta[self.row_clip] & (score > 0), score + 1.0, score)
            # Descriptions: every meaningful search word appears in a described shot.
            described = np.zeros(n, dtype=bool)
            for ci, c in enumerate(self.clips):
                for cap in c["captions"]:
                    if caption_match(text, cap):
                        described[self.row_index[ci] + cap["idx"]] = True
            score = np.where(described, np.maximum(score, 0.7) + 0.3, score)
            if found is not None:  # the moments the named person is seen first
                score = np.where(facelib.person_rows(self, found) & (score > 0), score + 0.3, score)
            score[~keep[self.row_clip]] = -1
            best = {}
            for r in np.argsort(-score):
                if score[r] <= 0:
                    break
                ci, fi = self.rows[r]
                why = (["keyword"] if tagged[ci] else []) + (["description"] if described[r] else []) \
                    + (["picture"] if pic[r] > 0 else []) \
                    + (["sound"] if snd[r] > 0 else [])
                best.setdefault(ci, []).append((float(score[r]), fi, why))
            # Two groups: "match" = a description or your keyword says it (what happens in the
            # shot), "similar" = only the picture/sound looks like it. Matches first.
            def group(hits):
                return "match" if any({"description", "keyword"} & set(w) for _, _, w in hits) else "similar"
            # Camera / folder named in the search first ("dji cooking": DJI clips that match lead).
            for ci, hits in sorted(best.items(), key=lambda kv: (not meta[kv[0]], group(kv[1]) != "match", -kv[1][0][0])):
                g = group(hits)
                if g == "match":  # lead with the described / tagged moment
                    hits = sorted(hits, key=lambda h: not ({"description", "keyword"} & set(h[2])))
                frames = [{**self.clips[ci]["frames"][fi], "score": round(s, 3), "why": why}
                          for s, fi, why in hits[:6]]
                results.append({**self.summary(ci, frames), "group": g})
            # What's said (transcripts, summaries): one more layer, kept recognisable. Clips the
            # other layers found keep their place and get the line that says it; clips only the
            # spoken layer finds (the words said in a row, or all of them in its summary / topic
            # tags) come as their own group, "Said in the video", after the matches.
            shown = set(best)
            if self.transcripts and not sound_only:
                byid = {r["id"]: r for r in results}
                extra = []
                for ci, h in self.spoken_hits(text, keep, "mixed"):
                    sr = self.spoken_result(ci, h)
                    if sr["id"] in byid:
                        byid[sr["id"]]["said"] = sr["said"]
                    elif len(extra) < MAX_SPOKEN:
                        extra.append({**sr, "group": "said"})
                        shown.add(ci)
                at = max((i + 1 for i, r in enumerate(results) if r["group"] == "match"), default=0)
                results[at:at] = extra
            # "Maybe": the next clips by picture score that still stand out, shown faded.
            if not sound_only:
                L[~keep[self.row_clip]] = -1e9
                for r in np.argsort(-L):
                    ci, fi = self.rows[r]
                    if z[r] < MAYBE or len(weak) >= MAX_MAYBE:
                        break
                    if ci not in shown:
                        shown.add(ci)
                        weak.append(self.summary(ci, [self.clips[ci]["frames"][fi]]))
        elif found is not None:
            results = facelib.person_results(self, found, keep)
        elif not has_meta:
            # A folder or a date reads best in shooting order; anything else newest first.
            for ci, c in sorted(enumerate(self.clips), key=lambda x: x[1]["date"] or "", reverse=not in_order):
                if keep[ci]:
                    f = c["frames"]
                    # Only filters ("drone in Gaspésie", "2019"): every clip left is a match.
                    results.append({**self.summary(ci, [f[len(f) // 2]] if f else []), "group": "match"})
        return {"query": q, "visual": text, "favorites": favs_only,
                "people": [self.people_data["people"].get(p, {}).get("name") for k in found for p in k.split("|")] if found else [],
                "cameras": sorted(cams_chosen if cams_chosen is not None and cameras is None else cameras or []),
                "dateLabel": label, "results": results,
                "sounds": sound_labels, "maybe": weak}

    def facets(self):
        """What the phone's filter chips offer: cameras, years and shoots, with clip counts."""
        cams = Counter(c["camera"] for c in self.clips if c["camera"])
        years = Counter(c["day"].year for c in self.clips if c["day"])
        shoots = {}
        for c in self.clips:
            s = shoots.setdefault(c["shoot"], {"name": Path(c["shoot"]).name, "count": 0, "date": None})
            s["count"] += 1
            if c["date"] and (s["date"] is None or c["date"] < s["date"]):
                s["date"] = c["date"]
        folders = sorted(shoots.values(), key=lambda s: (s["date"] or "", s["name"]), reverse=True)
        for s in folders:
            s["year"] = int(s["date"][:4]) if s["date"] else (int(s["name"][:4]) if s["name"][:4].isdigit() else None)
        return {"cameras": [{"name": k, "count": v} for k, v in sorted(cams.items(), key=lambda kv: (-kv[1], kv[0]))],
                "years": [{"year": k, "count": v} for k, v in sorted(years.items(), reverse=True)],
                "folders": folders,
                "lengths": {"short": sum(1 for c in self.clips if length_ok(c["duration"], "short")),
                            "long": sum(1 for c in self.clips if length_ok(c["duration"], "long"))},
                "favorites": sum(1 for c in self.clips if c["favorite"])}

    def same_folder(self, ci):
        """Every clip of this clip's shoot (camera subfolders included), in recording order."""
        shoot = self.clips[ci]["shoot"]
        mine = sorted((j for j, c in enumerate(self.clips) if c["shoot"] == shoot),
                      key=lambda j: (self.clips[j]["date"] or "", self.clips[j]["name"]))
        out = []
        for j in mine:
            f = self.clips[j]["frames"]
            out.append({**self.summary(j, [f[len(f) // 2]] if f else []), "current": j == ci})
        return {"folder": Path(shoot).name, "clips": out}

    def match(self, text):
        """SigLIP's own yes/no score (logit) that a frame shows `text`.

        Tried as typed and as "a photo of …" (SigLIP was trained on captions, so the
        template often helps); the higher one wins.
        """
        m = model.load()[0]
        scale, bias = float(m.logit_scale.exp()), float(m.logit_bias)
        qv = model.embed_text([text, f"a photo of {text}"])
        return (scale * (self.vectors @ qv.T) + bias).max(axis=1)


LIB = None
PHOTOS = None  # photolib.Photos: every indexed photo, for the Photos timeline
# What the engine is doing while it starts (GET /api/status), for the apps' loading line.
STATUS = {"ready": False, "model": False, "syncing": False, "stage": "Starting", "clips": 0, "folders": 0,
          "started": time.time(), "version": 0}  # version: +1 each time the videos or photos are swapped


def lut_settings() -> dict:
    """Settings → LUTs: your rules, the LUT files there are, and each camera / log profile in the
    library with the LUT it gets now and the one it would get without your rules."""
    return {"rules": luts.rules(), "files": luts.files(), "dir": str(luts.DIR),
            "cameras": LIB.lut_cameras() if LIB is not None else []}


def library_changed():
    """The apps refresh what they show when this number changes (GET /api/status)."""
    STATUS["version"] += 1


def loading(path: str) -> bool:
    """A request the engine can't answer until the library is loaded."""
    return LIB is None and (path.startswith("/api/") or path.startswith("/thumb/") or path.startswith("/face/")
                            or path.startswith("/pthumb/") or path.startswith("/pface/")) \
        and path != "/api/status"


_local = threading.local()


def thumb_db(path):
    """One read-only connection per folder index and thread, reused for every thumbnail."""
    cons = _local.__dict__.setdefault("cons", {})
    if path not in cons:
        cons[path] = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    return cons[path]


def thumb_jpeg(stem, cid, idx):
    """A stored thumbnail (DJI log ones coloured here, not when indexed), or None."""
    try:
        row = thumb_db(LIB.dbs[stem]).execute(
            "SELECT thumb FROM frames WHERE clip_id=? AND idx=?", (int(cid), int(idx))).fetchone()
    except (KeyError, ValueError, sqlite3.Error):
        return None
    if not row:
        return None
    data = row[0]
    lut = LIB.thumb_luts.get(f"{stem}:{cid}")
    if lut:
        try:
            data = luts.jpeg(data, lut)
        except Exception:
            pass
    return data


# ---- photos in search (vf.photolook gave them search vectors, faces and descriptions) -----------

PHOTO_RESULTS = 300
# "photos of Alex", "pictures from the beach", "Alex photos", "photos de Alex": only photos.
# "videos of …", "clips of …", "footage of …", "vidéos de …": only videos.
ONLY_LEAD = re.compile(r"^\s*(?:(?P<p>photos?|pictures?|pics?|images?)|(?P<v>vid[eé]os?|clips?|footage))"
                       r"(?:\s+(?:of|from|with|de|du|des|avec)\b)?\s*", re.I)
ONLY_TAIL = re.compile(r"\s+(?:(?P<p>photos|pictures|pics)|(?P<v>vid[eé]os|clips|footage))\s*$", re.I)


def pet_videos(q: str, f: dict) -> dict:
    """Clips a named pet is in (vf.pets): with other words, the search for them kept to those clips;
    alone, every one, newest first, opening on the frames the cat is in."""
    lib = LIB
    names, rest = petlib.pet_filter(q)
    vids = petlib.load(videos=True)
    frames = None
    for name in names:
        mine = {h["clip"]: h["frames"] for h in vids.get(name, [])}
        frames = mine if frames is None else {c: sorted(set(frames[c]) | set(fs)) for c, fs in mine.items() if c in frames}
    frames = frames or {}
    at = getattr(lib, "_pet_index", None)
    if at is None or len(at) != len(lib.clips):
        at = lib._pet_index = {c["id"]: i for i, c in enumerate(lib.clips)}
    if rest:
        res = lib.search(rest, f)
        for key in ("results", "maybe"):
            res[key] = [c for c in res.get(key) or [] if c["id"] in frames]
        res["query"] = q
        return res
    out = []
    for cid, fis in frames.items():
        ci = at.get(cid)
        if ci is None:
            continue
        fr = lib.clips[ci]["frames"]
        out.append({**lib.summary(ci, [{**fr[i], "why": ["pet"]} for i in fis[:6] if i < len(fr)]), "group": "match"})
    out.sort(key=lambda c: c["date"] or "", reverse=True)
    return {"query": q, "visual": q, "results": out, "maybe": [], "sounds": [], "people": [],
            "cameras": [], "favorites": False, "dateLabel": None}


def only_kind(q: str):
    """("photo" | "video" | None, the search without those words)."""
    for rx in (ONLY_LEAD, ONLY_TAIL):
        m = rx.search(q)
        if m:
            rest = (q[:m.start()] + " " + q[m.end():]).strip()
            # "photo booth", a lone "clips": a thing to look for, not a filter.
            if rx is ONLY_LEAD and not re.match(r"\s*\S+\s+(of|from|with|de|du|des|avec)\b", q, re.I) \
                    and not m.group(0).strip().lower().endswith("s"):
                continue
            if not rest:
                continue
            return ("photo" if m.group("p") else "video"), rest
    return None, q
GENERIC_FOLDER_WORDS = {"photos", "photo", "images", "image", "phone", "export", "exports", "camera", "raw",
                        "jpeg", "jpg", "heic", "edited", "originals", "selects"}


def photo_folder_words(folder):
    """Words of the photo folder's own name and its parent's ("2024-09-15-beach-day/photos")."""
    out = set()
    for part in Path(folder).parts[-2:]:
        out |= {w for w in words(part.replace("-", " ").replace("_", " "))
                if len(w) >= 4 and not w.isdigit() and w not in GENERIC_FOLDER_WORDS}
    return out


def photo_day(p):
    if "_day" not in p:
        try:
            p["_day"] = date.fromisoformat(p["date"][:10]) if p.get("date") else None
        except ValueError:
            p["_day"] = None
    return p["_day"]


def photo_match(ph, text):
    """SigLIP's yes/no score (logit) per photo, as Library.match; -30 for photos not looked at yet."""
    m = model.load()[0]
    scale, bias = float(m.logit_scale.exp()), float(m.logit_bias)
    qv = model.embed_text([text, f"a photo of {text}"]).astype(np.float32)
    L = np.full(len(ph.items), -30.0)
    for a in range(0, len(ph.items), 20000):
        b = min(a + 20000, len(ph.items))
        L[a:b] = (scale * (ph.vectors[a:b].astype(np.float32) @ qv.T) + bias).max(axis=1)
    L[~ph.looked] = -30.0
    return L


def photo_search(q: str, f: dict | None = None, limit: int = PHOTO_RESULTS, shots: bool | None = None) -> dict:
    """Photos for a search, read the way Library.search reads it: dates, people, in:folder, folder
    words, file names, then the picture (SigLIP) and the photo's description. Things photos don't
    have (favorites, cameras, length, what's said) give no photos."""
    ph, lib, f = PHOTOS, LIB, f or {}
    none = {"photos": [], "photosTotal": 0}
    if ph is None or lib is None or not ph.items:
        return none
    if f.get("cameras") or f.get("length"):
        return none
    favs = bool(FAVORITES.search(q)) or bool(f.get("favorites"))
    if FAVORITES.search(q):
        q = re.sub(r"\s+", " ", FAVORITES.sub(" ", q)).strip()
    if transcripts.speaker_query(q) or transcripts.spoken_query(q)[0] is not None:
        return none
    q2, exact = q, None
    if (m := IN_FOLDER.search(q2)):
        exact = m.group(1).strip('"').lower()
        q2 = (q2[:m.start()] + " " + q2[m.end():]).strip()
    chosen = f.get("folder", "").lower() or None
    # File names ("IMG_1234", "DSC01234").
    named, rest = None, []
    for w in re.findall(r"\S+", q2):
        key = w.lower().rsplit(".", 1)[0] if "." in w else w.lower()
        if len(key) >= 4 and any(ch.isdigit() for ch in key) and not re.fullmatch(r"(19|20)\d\d", key):
            hits = {i for i, p in enumerate(ph.items) if key in p["name"].lower()}
            if hits:
                named = hits if named is None else named | hits
                continue
        rest.append(w)
    q2 = " ".join(rest)
    facelib.apply_photo_people(ph, lib)
    kinds, q2 = knowledge.kind_filter(q2)  # "drone", "360": photos from that kind of camera (before names)
    found, q2 = facelib.person_filter(lib, q2)
    pets_found, q2 = petlib.pet_filter(q2)  # "Milo on the couch": the photos the cat is in
    cameras, q2 = lib.camera_filter(q2)
    if cameras is not None:  # photos don't know their camera yet
        return none
    text, rng, _ = dates.parse(q2)
    near, text, _ = places.near_filter(text)
    rng2 = f.get("dates")
    year = (date(f["year"], 1, 1), date(f["year"], 12, 31)) if f.get("year") else None
    # Folder words, as for videos: those folders first, the words taken out of the search.
    qw = words(text)
    matched, used = set(), set()
    if qw and exact is None:
        for p in ph.items:
            fw = p.get("_fw")
            if fw is None:
                fw = p["_fw"] = photo_folder_words(p["folder"])
            if hit := qw & fw:
                matched.add(p["folder"])
                used |= hit
    if matched:
        text = " ".join(w for w in re.findall(r"\S+", text) if words(w).isdisjoint(used))
    with_people = None
    if found is not None:
        sets = []
        for key in found:
            s_ = set()
            if key.startswith("group:"):  # one merged group alone
                s_ |= set(facelib.group_photos(ph, lib, key[6:]))
            else:
                for pid in key.split("|"):
                    s_ |= set(getattr(ph, "person_photos", {}).get(pid, {}))
            sets.append(s_)
        with_people = set.intersection(*sets) if sets else set()
    if pets_found is not None:
        at = getattr(ph, "_index", None)
        if at is None or len(at) != len(ph.items):
            at = ph._index = {p["id"]: i for i, p in enumerate(ph.items)}
        for ids in pets_found.values():
            s_ = {at[x] for x in ids if x in at}
            with_people = s_ if with_people is None else with_people & s_
    keep = np.array([in_dates(photo_day(p), rng) and in_dates(photo_day(p), rng2) and in_dates(photo_day(p), year)
                     and (exact is None or exact in (x.lower() for x in Path(p["folder"]).parts))
                     and (chosen is None or chosen in (x.lower() for x in Path(p["folder"]).parts))
                     and (named is None or i in named) and (with_people is None or i in with_people)
                     and (not favs or p.get("favorite"))
                     and (kinds is None or all(k(p) for k in kinds))
                     and (near is None or near(str(Path(p["folder"]) / p["name"]), p.get("camera"), p.get("date")))
                     for i, p in enumerate(ph.items)], dtype=bool)
    if named is None and not f.get("hidden"):
        gone = media.hidden_refs(lib, ph)[1]
        if gone:
            keep &= np.array([p["id"] not in gone for p in ph.items], dtype=bool)
    meta = np.array([p["folder"] in matched for p in ph.items], dtype=bool) if matched else None
    filtered = favs or named is not None or found is not None or pets_found is not None or kinds is not None or near is not None or exact is not None or chosen is not None \
        or rng is not None or rng2 is not None or year is not None
    why = {}
    if text:
        L = photo_match(ph, text)
        pr = 1 / (1 + np.exp(-L))
        lk = L[ph.looked]
        z = (L - (lk.mean() if len(lk) else 0)) / ((lk.std() if len(lk) else 1) or 1)
        confident = (pr >= MIN_MATCH) | ((z >= STAND_OUT) & (pr >= MIN_STAND_OUT))
        score = np.where(confident, np.clip(0.4 + pr / 0.08, 0.4, 1) + 0.05 * pr, 0)
        for i in np.nonzero(confident)[0]:
            why[i] = ["picture"]
        for i, cap in ph.captions.items():
            if keep[i] and caption_match(text, cap):
                score[i] = max(score[i], 0.7) + 0.3
                why[i] = why.get(i, []) + ["description"]
        # Your keywords beat what the models think; a word you hid on a photo takes it out.
        for i, p in enumerate(ph.items):
            if p.get("tags") and keep[i] and any(phrase_match(t, text) for t in p["tags"]):
                score[i] = max(score[i], 0.7) + 0.6
                why[i] = ["keyword"] + why.get(i, [])
            if p.get("not") and any(phrase_match(x, text) for x in p["not"]):
                score[i] = -1
        if meta is not None:
            score = np.where(meta & (score > 0), score + 1.0, score)
        score[~keep] = -1
        order = [i for i in np.argsort(-score) if score[i] > 0]
        if f.get("newest"):
            order.sort(key=lambda i: ph.items[i]["date"] or "", reverse=True)
    elif meta is not None or filtered:
        sel = keep & meta if meta is not None else keep
        order = sorted(np.nonzero(sel)[0], key=lambda i: ph.items[i]["date"] or "", reverse=True)
        score = None
    else:
        return none
    if shots is not None:  # the Screenshots switch (True), or Photos without them (False)
        order = [i for i in order if media.is_screenshot_photo(ph.items[i]["name"]) == shots]
    out = []
    for i in order[:limit]:
        p = ph.items[i]
        out.append({**{k: p.get(k) for k in ("id", "kind", "name", "path", "aspect", "thumb", "live", "date", "camera")},
                    "score": round(float(score[i]), 3) if score is not None else None,
                    "why": why.get(i, ["person" if found is not None else "folder" if meta is not None else "date"])})
    return {"photos": out, "photosTotal": len(order)}


PHOTO_JSON_KEYS = ("id", "kind", "name", "path", "aspect", "thumb", "live", "date", "camera")
PHOTO_FOLDER_STRIP = 120   # photos of the folder each side of this one on its page
PHOTO_SIMILAR = 16


def photo_details(pid: str) -> dict | None:
    """GET /api/photo?id=…: everything a photo's page shows, as the clip page has it: where and
    when, the description's shot / actions / keywords, who's in it, photos that look alike and
    the rest of its folder in shooting order."""
    ph, lib = PHOTOS, LIB
    p = ph.by_id.get(pid) if ph is not None else None
    if p is None:
        return None
    if not hasattr(ph, "_index"):
        ph._index = {q["id"]: i for i, q in enumerate(ph.items)}
    pi = ph._index[pid]
    item = lambda q: {k: q.get(k) for k in PHOTO_JSON_KEYS}
    cap = ph.captions.get(pi) or {}
    nots = p.get("not") or []
    keywords = [k for k in described_keywords([cap]) if not any(phrase_match(x, k) for x in nots)]
    actions = [a for a in described_actions([cap]) if not any(phrase_match(x, a) for x in nots)]
    # Who's in it: the same people as the videos, a face each (the biggest good one).
    people_out, boxes = [], []
    if lib is not None and ph.face_rows:
        facelib.apply_photo_people(ph, lib)
        if getattr(ph, "_faces_stamp", None) is not ph.face_person:
            at = {}
            for i, r in enumerate(ph.face_rows):
                at.setdefault(r[0], []).append(i)
            ph._faces_at, ph._faces_stamp = at, ph.face_person
        by = {}
        for i in ph._faces_at.get(pi, []):
            who = ph.face_person[i]
            if who is not None:
                by.setdefault(who, []).append(i)
            # Where each face is (0-1 of the picture), for the name shown on hover.
            x, y, w, h = ph.face_rows[i][2]
            d = lib.people_data["people"].get(who, {}) if who is not None else {}
            boxes.append({"x": round(x, 4), "y": round(y, 4), "w": round(w, 4), "h": round(h, 4),
                          "id": who, "name": d.get("name")})
        for who, fs in by.items():
            d = lib.people_data["people"].get(who, {})
            if d.get("hidden"):
                continue
            best = max(fs, key=lambda i: (ph.face_rows[i][3], ph.face_rows[i][2][2]))
            people_out.append({"id": who, "name": d.get("name"), "face": facelib.photo_face_url(ph, best), "faces": len(fs)})
        people_out.sort(key=lambda x: x["name"] is None)
    pet_people, pet_boxes = petlib.in_photo(p["id"])  # the cats, first (named, and few)
    people_out[0:0] = pet_people
    boxes += pet_boxes
    gone = media.hidden_refs(lib, ph)[1] if lib is not None else set()
    # Photos that look alike (SigLIP), from anywhere; the same burst (near-identical) left out.
    similar = []
    if ph.looked[pi]:
        v = ph.vectors[pi].astype(np.float32)
        S = np.full(len(ph.items), -1.0, np.float32)
        for a in range(0, len(ph.items), 20000):
            b = min(a + 20000, len(ph.items))
            S[a:b] = ph.vectors[a:b].astype(np.float32) @ v
        S[~ph.looked] = -1
        S[pi] = -1
        for j in np.argsort(-S)[:400]:
            if S[j] < SIMILAR_MIN or len(similar) >= PHOTO_SIMILAR:
                break
            q = ph.items[j]
            if q["id"] in gone or S[j] > 0.97:  # a copy or the next shot of a burst
                continue
            similar.append(item(q))
    # The folder, in shooting order, around this photo.
    if not hasattr(ph, "_by_folder"):
        byf = {}
        for q in ph.items:
            byf.setdefault(q["folder"], []).append(q)
        for v_ in byf.values():
            v_.sort(key=lambda q: (q["date"] or "", q["name"]))
        ph._by_folder = byf
    mates = [q for q in ph._by_folder.get(p["folder"], []) if q["id"] not in gone or q["id"] == pid]
    at = next((k for k, q in enumerate(mates) if q["id"] == pid), 0)
    strip = mates[max(0, at - PHOTO_FOLDER_STRIP):at + PHOTO_FOLDER_STRIP + 1]
    return {**item(p), "folder": p["folder"], "place": place(p["folder"]),
            "gps": place_of(str(Path(p["folder"]) / p["name"]), p.get("camera"), p.get("date")),
            "shot": cap.get("shot") or "", "keywords": keywords, "actions": actions,
            "described": bool(cap), "looked": bool(ph.looked[pi]),
            "tags": p.get("tags") or [], "favorite": bool(p.get("favorite")), "nots": nots,
            "people": people_out, "faceBoxes": boxes, "similar": similar, "folderItems": [item(q) for q in strip],
            "folderTotal": len(mates)}


_BY_PATH = {"key": None, "map": {}}


def place_of(path, camera, date):
    """Where it was shot (places.at); a guess also carries the photo or clip it comes from, as the
    grid shows it ("source"), so the apps can open it."""
    g = places.at(path, camera, date)
    if not g or not g.get("fromPath"):
        return g
    key = (len(LIB.clips), len(PHOTOS.items) if PHOTOS else 0)
    if _BY_PATH["key"] != key:
        m = {c["path"]: ("video", i) for i, c in enumerate(LIB.clips)}
        if PHOTOS:
            m.update({str(Path(q["folder"]) / q["name"]): ("photo", q["id"]) for q in PHOTOS.items})
        _BY_PATH.update(key=key, map=m)
    found = _BY_PATH["map"].get(g["fromPath"])
    if found:
        k, ref = found
        when = PHOTOS.by_id[ref].get("date") if k == "photo" else LIB.clips[ref]["date"]
        try:
            g["source"] = media._item(LIB, PHOTOS, when, k, ref)
        except (KeyError, IndexError, TypeError):
            pass
    return g


def set_photo_user(pid, tags=None, favorite=None, nots=None):
    """POST /api/photo/user: your keywords / favorite / hidden words for a photo, saved beside it."""
    p = PHOTOS.by_id[pid]
    clean = lambda xs: sorted({t.strip() for t in xs if isinstance(t, str) and t.strip()}, key=str.lower)
    if tags is not None:
        p["tags"] = clean(tags)
    if favorite is not None:
        p["favorite"] = bool(favorite)
    if nots is not None:
        p["not"] = clean(nots)
    store.update_photo_user(Path(p["folder"]), p["name"], tags=p.get("tags") or [],
                            favorite=bool(p.get("favorite")), **{"not": p.get("not") or []})
    return photo_details(pid)


def photo_face(stem, rid, n):
    """GET /pface/<stem>/<photo id>/<n>: the face cut from the photo (its preview when the face is
    big enough there, else from a 1600 px copy)."""
    from PIL import Image
    ph = PHOTOS
    if ph is None:
        return None
    if n.startswith("pet"):  # a cat from vf.pets: its whole body, a bit wider
        b = petlib.box(stem, rid, n)
        pi = next((i for i, p in enumerate(ph.items) if p["id"] == f"p:{stem}:{rid}"), None)
        if b is None or pi is None:
            return None
        x, y, w, h = b
        grow = 1.05
    else:
        hit = next((r for r in ph.face_rows if r[4] == stem and r[5] == int(rid) and r[1] == int(n)), None)
        if hit is None:
            return None
        pi, _, (x, y, w, h), *_ = hit
        grow = 1.6
    data = photo_thumb(stem, rid)
    if data is None:
        return None
    im = Image.open(io.BytesIO(data)).convert("RGB")
    if w * im.size[0] < 80:
        big = photo_full(ph.items[pi], 1600)
        if big:
            im = Image.open(io.BytesIO(big)).convert("RGB")
    W, H = im.size
    side = min(max(w * W, h * H) * grow, W, H)
    cx, cy = (x + w / 2) * W, (y + h / 2) * H
    left, top = min(max(cx - side / 2, 0), W - side), min(max(cy - side / 2, 0), H - side)
    im = im.crop((int(left), int(top), int(left + side), int(top + side))).resize((160, 160), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=88)
    return buf.getvalue()


def photo_thumb(stem, pid):
    """A photo's stored preview (JPEG), or None."""
    try:
        row = thumb_db(PHOTOS.dbs[stem]).execute("SELECT thumb FROM photos WHERE id=?", (int(pid),)).fetchone()
    except (AttributeError, KeyError, ValueError, sqlite3.Error):
        return None
    return row[0] if row else None


PHOTO_FULL = Path.home() / "Library/Caches/Video Finder/photos"


def photo_full(p, size):
    """The photo upright as a JPEG, at most `size` px (HEIC and RAW the phone can't all read):
    made by bin/photo-thumbs once, then kept (the oldest go past 2 GB)."""
    size = min(max(size, 256), 4096)
    try:
        st = os.stat(p["path"])
    except OSError:
        return None
    key = hashlib.sha1(f"{p['path']}|{st.st_size}|{st.st_mtime}|{size}".encode()).hexdigest()
    out = PHOTO_FULL / f"{key}.jpg"
    if not out.exists():
        PHOTO_FULL.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(f".{threading.get_ident()}.tmp.jpg")
        r = subprocess.run([str(photolib.TOOL), "--full", str(size), p["path"], str(tmp)], capture_output=True)
        if r.returncode != 0 or not tmp.exists():
            return None
        tmp.replace(out)
        files = sorted(PHOTO_FULL.glob("*.jpg"), key=lambda f: f.stat().st_mtime)
        total = sum(f.stat().st_size for f in files)
        while files and total > 2 << 30:
            f = files.pop(0)
            total -= f.stat().st_size
            f.unlink(missing_ok=True)
    return out.read_bytes()


def frame_jpeg(frame):
    """A frame's thumbnail from its "/thumb/<stem>/<clip>/<idx>" path (for Ask Claude's contact sheets)."""
    parts = unquote(frame["thumb"]).split("/")[2:5]
    return thumb_jpeg(*parts) if len(parts) == 3 else None


_RELOAD = threading.Lock()
SYNC_JOBS = {}  # shoot -> {"state": running/done/failed, "track", "message", "suggestions", "log"}


def start_sync(shoot: str, track: str | None = None, pair: tuple | None = None):
    """Sync in the background (a few minutes of listening); the app polls /api/sync_status."""
    if SYNC_JOBS.get(shoot, {}).get("state") == "running":
        return SYNC_JOBS[shoot]
    job = SYNC_JOBS[shoot] = {"state": "running", "track": track, "message": "", "suggestions": [], "log": []}

    def work():
        log = lambda m: job["log"].append(str(m))
        try:
            if pair:
                camsync.sync(Path(shoot), *pair, log=log)
                r = {"ok": True, "message": "Synced from the two clips you lined up."}
            else:
                r = camsync.auto(Path(shoot), track, log=log)
            ids = {os.path.relpath(c["path"], shoot): c["id"] for c in LIB.clips if c["shoot"] == shoot}
            job["suggestions"] = [{**p, "a_id": ids.get(p["a"]), "b_id": ids.get(p["b"])}
                                  for p in r.get("suggestions", []) if ids.get(p["a"]) and ids.get(p["b"])]
            job.update(state="done" if r.get("ok") else "failed", message=r.get("message", ""))
        except Exception as e:
            job.update(state="failed", message=f"Sync stopped: {e}")
    threading.Thread(target=work, daemon=True).start()
    return job


TRANSCRIBE_JOBS = {}  # clip id -> {"state": detecting/detected/waiting/transcribing/done/silent/failed, ...}
_TRANSCRIBING = threading.Semaphore(1)  # one model run at a time: each one uses the whole GPU


def transcript_job(cid):
    return TRANSCRIBE_JOBS.get(cid, {"state": "idle"})


def start_detect(c):
    """Which language is spoken (a few seconds); the app polls /api/transcript/status."""
    old = TRANSCRIBE_JOBS.get(c["id"], {})
    if old.get("state") in ("detecting", "waiting", "transcribing"):
        return old
    job = TRANSCRIBE_JOBS[c["id"]] = {"state": "detecting", "message": "", "log": []}

    def work():
        log = lambda m: job["log"].append(str(m))
        t0 = time.time()
        try:
            d = transcribe.detect(Path(c["path"]), c["frames"], c["duration"], log=log)
            job.update(state="detected", seconds=round(time.time() - t0, 1), **d)
        except transcribe.NoSpeech as e:
            job.update(state="silent", message=str(e))
        except Exception as e:
            job.update(state="failed", message=f"Couldn't tell the language: {e}")
    threading.Thread(target=work, daemon=True).start()
    return job


def start_transcribe(c, language, speakers=True):
    """English -> Parakeet, anything else -> Whisper (vf.transcribe); saved when done."""
    old = TRANSCRIBE_JOBS.get(c["id"], {})
    if old.get("state") in ("waiting", "transcribing"):
        return old
    job = TRANSCRIBE_JOBS[c["id"]] = {"state": "waiting", "language": language, "name": transcribe.language_name(language),
                                      "engine": transcribe.engine_for(language), "progress": 0.0, "message": "", "log": []}

    def work():
        log = lambda m: job["log"].append(str(m))
        try:
            with _TRANSCRIBING:
                job["state"] = "transcribing"
                t0 = time.time()
                # What the user corrected before: its words as Whisper's prompt, its repeated fixes applied.
                prompt = ""
                if transcribe.engine_for(language) == "whisper":
                    prompt = corrections.vocabulary(corrections.read_log(), language)
                    if prompt:
                        log(f"vocabulary from corrections: {prompt[:120]}")
                t = transcribe.transcribe(Path(c["path"]), language, c["duration"] or 0, log=log,
                                          progress=lambda p: job.update(progress=round(p, 2)), prompt=prompt,
                                          speakers=speakers)
                job["seconds"] = round(time.time() - t0, 1)
            t = corrections.apply_rules(t, corrections.read_rules())
            t, written = transcripts.save(c["folder"], c["name"], t)
            LIB.set_transcript(c["id"], t)
            job.update(state="done", progress=1.0, written=written)
        except transcribe.NoSpeech as e:
            job.update(state="silent", message=str(e))
        except Exception as e:
            job.update(state="failed", message=f"Transcription stopped: {e}")
    threading.Thread(target=work, daemon=True).start()
    return job


def transcript_out(c):
    """What the clip page shows: the transcript (or null), whether it's in the index yet, the
    languages to pick from and any job."""
    t = LIB.transcripts.get(c["id"])
    if t and t.get("speakers"):  # voice prints stay in the index; the page needs the names
        t = {**t, "speakers": {k: {"name": v.get("name")} for k, v in t["speakers"].items()}}
    return {"transcript": t, "summary": transcripts.summary_of(t),
            "waiting": c["name"] in transcripts.pending(c["folder"]),
            "languages": [{"code": k, "name": v} for k, v in transcribe.LANGUAGES.items()],
            "job": transcript_job(c["id"])}


def reload_library(sources=None):
    """Swap in a library with the folders that changed re-read. Searches keep using the old one
    until the new one is ready; it borrows the old one's unchanged folders meanwhile."""
    global LIB
    with _RELOAD:  # the app's reload and the watcher's never run at once
        lib = load_library(old=LIB, busy=False, sources=sources)
        facelib.apply_people(lib, force=True)
        _WORDS.clear()  # keyed by object ids of the old library's descriptions
        LIB = lib
        library_changed()
        return len(LIB.clips)


_PHOTO_RELOAD = threading.Lock()


PHOTO_SNAPSHOT = photolib.CACHE / "timeline.pkl"
SNAPSHOT_EVERY = 600   # seconds between two saves of the snapshot (it's ~450 MB)
_snapshot_saved = 0.0


def _snapshot_code() -> str:
    """A snapshot is only read back by the code that wrote it."""
    return f"{Path(photolib.__file__).stat().st_mtime}"


def save_photo_snapshot(p, force=False):
    """The photo list as just built, so the next start shows it in a second instead of reading
    every folder photo index again (~20 s). Called before the list is shared: nothing changes it
    while it's written."""
    global _snapshot_saved
    if not force and time.time() - _snapshot_saved < SNAPSHOT_EVERY:
        return
    try:
        tmp = PHOTO_SNAPSHOT.with_suffix(".tmp")
        with open(tmp, "wb") as f:
            pickle.dump((_snapshot_code(), p.__dict__), f, protocol=5)
        os.replace(tmp, PHOTO_SNAPSHOT)
        _snapshot_saved = time.time()
    except Exception as e:
        print(f"Video Finder: photo snapshot not saved: {e}", flush=True)


def load_photo_snapshot():
    """The photos as the last run saw them (refreshed from the indexes right after), or None."""
    try:
        with open(PHOTO_SNAPSHOT, "rb") as f:
            code, state = pickle.load(f)
        if code != _snapshot_code():
            return None
        p = photolib.Photos.__new__(photolib.Photos)
        p.__dict__.update(state)
        return p
    except Exception:
        return None


def reload_photos(pull=True, walk=None):
    """Swap in the photos as the folder photo indexes now are (the old list serves meanwhile)."""
    global PHOTOS
    with _PHOTO_RELOAD:
        t0 = time.time()
        p = photolib.Photos(pull_first=pull, walk=walk)
        save_photo_snapshot(p, force=PHOTOS is None or getattr(PHOTOS, "from_snapshot", False))
        PHOTOS = p
        library_changed()
        print(f"Video Finder: {len(p.items)} photos from {len(p.sources)} folders in {time.time() - t0:.1f}s", flush=True)
        return len(p.items)


FULL_CHECK = 1800  # seconds between checks of every folder index, whatever the change file says
_quiet = {}


def nothing_saved(which: str) -> bool:
    """True when no folder index was saved on the NAS since `which` last looked: every save (from
    any Mac) rewrites one small file at the library root (store.mark_changed), so that one file is
    read instead of checking ~2600 index files every 2 minutes, which kept a busy NAS busier.
    Every FULL_CHECK seconds the full check runs anyway, for saves from older versions."""
    try:
        from . import people as peoplelib
        token = store.change_token(peoplelib.library_root(json.loads(ROOTS.read_text())))
    except (OSError, ValueError, AttributeError):
        token = None
    seen = _quiet.get(which)
    now = time.time()
    if token is not None and seen and seen[0] == token and now - seen[1] < FULL_CHECK:
        return True
    _quiet[which] = (token, now)
    return False


def stamps_differ(pairs) -> bool:
    """Any (local copy, folder) whose NAS index differs from the copy, checked 16 at a time."""
    from concurrent.futures import ThreadPoolExecutor

    def differs(pair):
        local, folder = pair
        try:
            st = (Path(folder) / store.DB_NAME).stat()
        except OSError:
            return False  # NAS offline: keep what's loaded
        stamp = Path(local).with_suffix(".stamp")
        return not stamp.exists() or stamp.read_text() != f"{st.st_size}:{st.st_mtime}"
    with ThreadPoolExecutor(16) as pool:
        return any(pool.map(differs, list(pairs)))


def changed(lib) -> bool:
    """Did another Mac (or a job here) update a folder index on the NAS since it was loaded?
    Also true when a folder was loaded from its saved part while an analysis wrote to it."""
    if getattr(lib, "stale", None):
        return True
    if nothing_saved("videos"):
        return False
    return stamps_differ(lib.sources)


DUPES_JOB = {"state": "idle"}


def start_dupes_scan():
    """Run vf.dupes in its own process (heavy numpy + ffmpeg); its progress shows in /api/dupes."""
    if DUPES_JOB.get("state") == "running":
        return DUPES_JOB
    DUPES_JOB.clear()
    DUPES_JOB.update(state="running", started=time.time(), message="Comparing clips…")

    def go():
        p = subprocess.Popen([sys.executable, "-m", "vf.dupes"], cwd=str(Path(__file__).resolve().parent.parent),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        DUPES_JOB["pid"] = p.pid
        for line in p.stdout:
            line = line.strip()
            if line:
                DUPES_JOB["message"] = line
        DUPES_JOB["state"] = "done" if p.wait() == 0 else "failed"
    threading.Thread(target=go, daemon=True).start()
    return DUPES_JOB


def empty_bin(every=6 * 3600):
    """Videos deleted 30 days ago leave the Bin for good."""
    while True:
        try:
            trash.purge(log=lambda m: print(f"Video Finder: {m}", flush=True))
        except OSError as e:
            print(f"Video Finder: bin not emptied: {e}", flush=True)
        time.sleep(every)


def watch(every=120, first=3):
    """Descriptions and new clips written elsewhere show up without restarting the app. While an
    analysis runs (here or on the other Mac) it saves a folder every few minutes: reload at most
    every parts.BUSY_RELOAD seconds then, and once more when it ends."""
    last = 0.0
    time.sleep(first)
    while True:
        try:
            transcripts.flush_all()  # ones that waited for a folder lock or the NAS
            corrections.flush()
        except Exception as e:
            print(f"Video Finder: transcripts not written yet: {e}", flush=True)
        try:
            if LIB is not None and not LIB.walked:
                # Soon after the start: newer indexes on the NAS (the start used the local copies),
                # new folders, and those an analysis was writing to.
                STATUS["syncing"] = True
                sources = Library.folder_indexes()
                if parts.out_of_date(LIB, sources):
                    t0 = time.time()
                    n = reload_library(sources)
                    last = time.time()
                    print(f"Video Finder: caught up with the folder indexes ({n} clips, {last - t0:.1f}s)", flush=True)
                else:
                    LIB.walked = True
                STATUS["syncing"] = False
            elif LIB is not None and changed(LIB):
                busy = parts.analysis_running(LIB.sources)
                if not busy or time.time() - last >= parts.BUSY_RELOAD:
                    t0 = time.time()
                    n = reload_library()
                    last = time.time()
                    print(f"Video Finder: folder indexes changed, reloaded ({n} clips, {last - t0:.1f}s"
                          f"{', analysis running' if busy else ''})", flush=True)
            elif LIB is not None:
                facelib.apply_people(LIB)  # names / merges from the other Mac
            if PHOTOS is not None and PHOTOS.changed(quick=nothing_saved("photos")):
                reload_photos(walk=False)  # new folders come with the app's reload after each step
        except Exception as e:  # never take the engine down
            STATUS["syncing"] = False
            print(f"Video Finder: reload failed: {e}", flush=True)
        time.sleep(every)


def content_disposition(name: str) -> str:
    """attachment; filename="C0001_1080p.mp4" (ASCII fallback) plus the UTF-8 name."""
    plain = re.sub(r'[^A-Za-z0-9._ -]', "_", name) or "video.mp4"
    return f'attachment; filename="{plain}"; filename*=UTF-8\'\'{quote(name)}'


EXPORTS = None  # export.Jobs, made at startup
STREAMS = None  # stream.Streams, made at startup


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body: bytes, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_image(self, data: bytes):
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Cache-Control", "max-age=86400")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_export(self, job, head=False):
        """A finished download, with Range (one range, as the phone server serves /video)."""
        found = EXPORTS.file(job)
        if not found:
            return self.send(404, json.dumps({"error": "not ready"}).encode())
        path, name = found
        try:
            f = open(path, "rb")
        except OSError:
            return self.send(404, json.dumps({"error": "file not reachable"}).encode())
        with f:
            size = os.fstat(f.fileno()).st_size
            start, end, code = 0, size - 1, 200
            m = re.match(r"bytes=(\d*)-(\d*)$", (self.headers.get("Range") or "").strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                if start >= size or end < start:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
            self.send_response(code)
            self.send_header("Content-Type", "video/quicktime" if path.lower().endswith(".mov") else "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Disposition", content_disposition(name))
            self.send_header("Content-Length", str(end - start + 1))
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if head:
                return
            f.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    chunk = f.read(min(left, 1 << 20))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def send_stream(self, segment: bool, qs: dict):
        """HLS for the phone (vf/stream.py): ?id=&q=auto|1080|360&lut=1|0, plus start=<s> for the playlist
        or n=<segment> for a segment."""
        one = lambda k, d="": (qs.get(k) or [d])[0]
        c = next((c for c in LIB.clips if c["id"] == one("id")), None)
        if c is None:
            return self.send(404, b"{}")
        quality, lut = one("q", "auto"), one("lut", "1") not in ("0", "false")
        if quality not in stream.QUALITIES:
            return self.send(400, json.dumps({"error": "quality"}).encode())
        if c["path"].lower().endswith(".insv"):  # 360: the phone plays its own preview
            return self.send(415, json.dumps({"error": "unsupported"}).encode())
        try:
            if not segment:
                start = float(one("start", "0") or 0)
                text = STREAMS.playlist(c, quality, lut, start)
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Cache-Control", "no-store")
                body = text.encode()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            n = int(one("n", "-1"))
        except (ValueError, OSError) as e:
            return self.send(400, json.dumps({"error": str(e)[:200]}).encode())
        if n < 0 or (c["duration"] and n >= len(stream.durations(c["duration"]))):
            return self.send(404, json.dumps({"error": "no such segment"}).encode())
        path = STREAMS.segment(c, quality, lut, n)
        if path is None:
            return self.send(503, json.dumps({"error": "not ready"}).encode())
        try:
            data = path.read_bytes()
        except OSError:  # replaced by a newer run between the check and the read
            path = STREAMS.segment(c, quality, lut, n)
            data = path.read_bytes() if path else b""
        if not data:
            return self.send(503, json.dumps({"error": "not ready"}).encode())
        self.send(200, data, "video/mp2t")

    def do_HEAD(self):
        url = urlparse(self.path)
        if url.path.startswith("/export/"):
            return self.send_export(url.path[len("/export/"):], head=True)
        self.send(405, b"{}")

    def do_POST(self):
        if loading(urlparse(self.path).path):
            return self.send(503, json.dumps({"error": "starting", "status": STATUS}).encode())
        return self._post()

    def _post(self):
        """POST /api/clip/user {"id", "tags"?, "favorite"?, "not"?}
           POST /api/clip/reject {"id", "q", "dry"}   ("not accurate" for a search)
           POST /api/resolve/add {"paths", "bin"?}   (import files into a bin of the open Resolve project)
           POST /api/ask {"q", "max"?}   (Ask Claude: answer, results like /api/search, usage)
           POST /api/transcript/detect {"id"}   (which language; poll /api/transcript/status)
           POST /api/transcript/start {"id", "language", "replace"?}   (409 over hand corrections without replace)
           POST /api/transcript/edit {"id", "index", "text"}   (correct one line)
           POST /api/transcript/summarize {"id"}   (Claude Haiku writes the summary + tags; 503 no_key)
           POST /api/transcript/summary {"id", "summary", "tags", "model"?}   (a summary written elsewhere: MCP agent)"""
        path = urlparse(self.path).path
        if path == "/api/corrections/rule":
            # {"language", "from", "to"?, "enabled"}: turn an automatic fix on/off, or add one.
            try:
                rules = corrections.set_rule(str(body["language"]), str(body["from"]), body.get("to"),
                                             bool(body.get("enabled", True)))
            except KeyError as e:
                return self.send(404, json.dumps({"error": f"no rule for {e}"}).encode())
            except OSError as e:
                return self.send(503, json.dumps({"error": str(e)}).encode())
            return self.send(200, json.dumps({"rules": rules}).encode())
        if path not in ("/api/clip/user", "/api/photo/user", "/api/clip/reject", "/api/sync", "/api/ask", "/api/export",
                        "/api/pets/not", "/api/places/no", "/api/places/set", "/api/resolve/add",
                        "/api/luts", "/api/luts/import") \
                and not path.startswith("/api/people/") and not path.startswith("/api/transcript/") \
                and not path.startswith("/api/dupes/") and not path.startswith("/api/bin/") \
                and not path.startswith("/api/hidden/"):
            return self.send(404, b"{}")
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if path == "/api/luts":
            # {"rules": [...]}: replace them all, or {"camera", "gamma"?, "lut"?: name | "" | null}:
            # set one (null = back to the built-in choice). Clips get the new LUT at once.
            try:
                if "rules" in body:
                    luts.save_rules(list(body["rules"]))
                else:
                    luts.set_rule(str(body.get("camera") or ""), str(body.get("gamma") or ""), body.get("lut"))
            except (ValueError, TypeError) as e:
                return self.send(400, json.dumps({"error": str(e)}).encode())
            except OSError as e:
                return self.send(503, json.dumps({"error": str(e)}).encode())
            LIB.apply_luts()
            library_changed()
            return self.send(200, json.dumps(lut_settings()).encode())
        if path == "/api/luts/import":
            # {"path": "/…/file.cube"}: copied into luts/custom/; {"name"} is what rules use.
            try:
                name = luts.import_file(str(body.get("path") or ""))
            except (ValueError, OSError) as e:
                return self.send(400, json.dumps({"error": str(e)}).encode())
            return self.send(200, json.dumps({"name": name, **lut_settings()}).encode())
        if path == "/api/resolve/add":
            # {"paths", "bin"?}: "Copy to" also puts the copies in a bin of the open Resolve project.
            from . import montage
            paths = [str(x) for x in body.get("paths", []) if Path(str(x)).is_file()]
            try:
                n = montage.add_to_bin(paths, str(body.get("bin") or "Video Finder"))
            except Exception as e:  # Resolve not running, scripting off, no project…
                return self.send(503, json.dumps({"error": str(e)}).encode())
            return self.send(200, json.dumps({"added": n}).encode())
        if path == "/api/places/set":
            # {"id", "lat", "lon"}: you put it there on the map (lat/lon null: back to the guess).
            iid = str(body.get("id", ""))
            if iid.startswith("p:"):
                p = PHOTOS.by_id.get(iid) if PHOTOS else None
                where = str(Path(p["folder"]) / p["name"]) if p else None
            else:
                c = next((c for c in LIB.clips if c["id"] == iid), None)
                where = c["path"] if c else None
            if where is None:
                return self.send(404, b"{}")
            try:
                ok = places.set_place(where, body.get("lat"), body.get("lon"))
            except (OSError, ValueError, TypeError) as e:
                return self.send(503, json.dumps({"error": str(e)}).encode())
            return self.send(200 if ok else 404, json.dumps({"ok": ok}).encode())
        if path == "/api/places/no":
            # {"id", "scope": "file" | "folder" | "camera"}: that guess of where it was shot is wrong
            # (for this file, its folder, or its camera that day). Kept in the places file.
            iid, scope = str(body.get("id", "")), str(body.get("scope", "file"))
            if iid.startswith("p:"):
                p = PHOTOS.by_id.get(iid) if PHOTOS else None
                target = (str(Path(p["folder"]) / p["name"]), p.get("camera"), p.get("date")) if p else None
            else:
                c = next((c for c in LIB.clips if c["id"] == iid), None)
                target = (c["path"], c["camera"], c["date"]) if c else None
            if target is None:
                return self.send(404, b"{}")
            try:
                ok = places.say_no(target[0], scope, target[1], target[2])
            except OSError as e:
                return self.send(503, json.dumps({"error": str(e)}).encode())
            return self.send(200 if ok else 404, json.dumps({"ok": ok}).encode())
        if path == "/api/pets/not":
            # {"name", "id"}: that clip or photo isn't this cat (kept in the pets file, for every Mac).
            name, item = str(body.get("name", "")).removeprefix("pet:"), str(body.get("id", ""))
            try:
                ok = item and petlib.not_this(name, item)
            except OSError as e:
                return self.send(503, json.dumps({"error": str(e)}).encode())
            return self.send(200 if ok else 404, json.dumps({"ok": bool(ok)}).encode())
        if path == "/api/photo/user":
            # {"id", "tags"?, "favorite"?, "not"?}: saved in the photo folder's user file.
            if PHOTOS is None or body.get("id") not in PHOTOS.by_id:
                return self.send(404, b"{}")
            try:
                out = set_photo_user(body["id"], body.get("tags"), body.get("favorite"), body.get("not"))
            except OSError as e:
                return self.send(503, json.dumps({"error": str(e)}).encode())
            return self.send(200, json.dumps(out).encode())
        if path in ("/api/hidden/add", "/api/hidden/remove"):
            # {"camera", "from", "to"} (YYYY-MM-DD) / {"id"}: vf.hidden, a file beside the people file.
            try:
                if path.endswith("/add"):
                    if not body.get("camera") or not body.get("from"):
                        return self.send(400, json.dumps({"error": "camera and from needed"}).encode())
                    out = hidden.add(body["camera"], body["from"], body.get("to") or body["from"])
                else:
                    hidden.remove(body.get("id", ""))
                    out = {"ok": True}
            except OSError as e:
                return self.send(503, json.dumps({"error": str(e)}).encode())
            return self.send(200, json.dumps(out).encode())
        if path.startswith("/api/dupes/") or path.startswith("/api/bin/"):
            return self.duplicates_post(path, body)
        if path.startswith("/api/transcript/"):
            c = next((c for c in LIB.clips if c["id"] == body.get("id")), None)
            if c is None:
                return self.send(404, b"{}")
            if path == "/api/transcript/detect":
                return self.send(200, json.dumps(start_detect(c)).encode())
            if path == "/api/transcript/start":
                lang = str(body.get("language", "")).strip().lower()
                if not re.fullmatch(r"[a-z]{2,3}", lang):
                    return self.send(400, json.dumps({"error": "language"}).encode())
                old = LIB.transcripts.get(c["id"])
                if old and old.get("edited") and not body.get("replace"):
                    return self.send(409, json.dumps({"error": "edited", "message":
                                                      "This transcript has your corrections: transcribing again replaces them."}).encode())
                return self.send(200, json.dumps(start_transcribe(c, lang, bool(body.get("speakers", True)))).encode())
            if path in ("/api/transcript/summarize", "/api/transcript/summary"):
                t = LIB.transcripts.get(c["id"])
                if t is None:
                    return self.send(404, json.dumps({"error": "no transcript"}).encode())
                if path == "/api/transcript/summary":
                    text = str(body.get("summary") or "").strip()
                    if not text or not isinstance(body.get("tags", []), list):
                        return self.send(400, json.dumps({"error": "summary and tags (a list) are needed"}).encode())
                    data, model = {"summary": text, "tags": body.get("tags") or []}, str(body.get("model") or "mcp")
                else:
                    t0 = time.time()
                    try:
                        ci = next(i for i, x in enumerate(LIB.clips) if x["id"] == c["id"])
                        faces = [p["name"] for p in facelib.in_clip(LIB, ci) if p.get("name")]
                        data, usage = summarize.summarize(t, faces)
                    except summarize.NoKey:
                        return self.send(503, json.dumps({"error": "no_key"}).encode())
                    except summarize.SummaryError as e:
                        summarize.log_usage(c["name"], None, time.time() - t0, str(e))
                        return self.send(502, json.dumps({"error": str(e)}).encode())
                    summarize.log_usage(c["name"], usage, time.time() - t0)
                    model = ask.MODEL
                try:
                    t, written = transcripts.save(c["folder"], c["name"],
                                                  transcripts.with_summary(t, data["summary"], data["tags"], model))
                except OSError as e:
                    return self.send(503, json.dumps({"error": str(e)}).encode())
                LIB.set_transcript(c["id"], t)
                return self.send(200, json.dumps({**transcript_out(c), "written": written}).encode())
            if path == "/api/transcript/speaker":
                # {"id", "speaker": "S2", "name": "Max"}: who that voice is ("" forgets it).
                t = LIB.transcripts.get(c["id"])
                try:
                    t, written = transcripts.save(c["folder"], c["name"],
                                                  transcripts.name_speaker(t or {}, str(body["speaker"]), body.get("name")))
                except KeyError as e:
                    return self.send(404, json.dumps({"error": f"no speaker {e}"}).encode())
                except OSError as e:
                    return self.send(503, json.dumps({"error": str(e)}).encode())
                LIB.set_transcript(c["id"], t)
                return self.send(200, json.dumps({**transcript_out(c), "written": written}).encode())
            if path == "/api/transcript/edit":
                t = LIB.transcripts.get(c["id"])
                try:
                    i = int(body["index"])
                    if t is None or not 0 <= i < len(t["segments"]):
                        return self.send(404, b"{}")
                    text = re.sub(r"\s+", " ", str(body["text"])).strip()
                    if text != t["segments"][i]["text"] and text != t["segments"][i].get("orig"):
                        try:  # learn from it (vf.corrections); never in the way of saving
                            corrections.record(c, t["segments"][i], text, t)
                        except Exception as e:
                            print(f"Video Finder: correction not logged: {e}", flush=True)
                    t, written = transcripts.save(c["folder"], c["name"], transcripts.edit(t, i, text))
                except (KeyError, ValueError, TypeError) as e:
                    return self.send(400, json.dumps({"error": str(e)}).encode())
                except OSError as e:
                    return self.send(503, json.dumps({"error": str(e)}).encode())
                LIB.set_transcript(c["id"], t)
                return self.send(200, json.dumps({**transcript_out(c), "written": written}).encode())
            return self.send(404, b"{}")
        if path == "/api/export":
            # {"id", "quality": "720"|"1080"|"2160"|"full", "lut": bool}: a download for the phone (vf/export.py).
            c = next((c for c in LIB.clips if c["id"] == body.get("id")), None)
            if c is None:
                return self.send(404, b"{}")
            # "start"/"end" (seconds): only that part of the clip (the app's In / Out points).
            part = (body["start"], body["end"]) if body.get("start") is not None and body.get("end") is not None else None
            try:
                out = EXPORTS.start(c, str(body.get("quality", "1080")), bool(body.get("lut", True)), part)
            except (TypeError, ValueError):
                return self.send(400, json.dumps({"error": "start and end must be seconds"}).encode())
            return self.send(200, json.dumps(out).encode())
        if path == "/api/ask":
            # {"q", "max"?}: Claude Haiku searches like Claude does through the MCP (vf/ask.py).
            code, out = ask.handle(LIB, body, frame_jpeg)
            return self.send(code, json.dumps(out).encode())
        if path.startswith("/api/people/"):  # name / merge / split (vf.facelib)
            if any(str(x).startswith("pet:") for x in [body.get("id")] + list(body.get("ids") or [])):
                return self.send(400, json.dumps({"error": "Pets are named and sorted by vf.pets"}).encode())
            try:
                out = facelib.post(LIB, path, body, PHOTOS)
            except (KeyError, ValueError, TypeError) as e:
                return self.send(400, json.dumps({"error": str(e)}).encode())
            except OSError as e:
                return self.send(503, json.dumps({"error": str(e)}).encode())
            return self.send(200 if out is not None else 404, json.dumps(out or {}).encode())
        if path == "/api/sync":
            # {"id", "track"}: find where that camera lines up; {"a", "ta", "b", "tb"}: two clips
            # (ids) and the seconds in each that show the same moment.
            byid = {c["id"]: c for c in LIB.clips}
            if "track" in body and body.get("id") in byid:
                job = start_sync(byid[body["id"]]["shoot"], track=body["track"])
            elif body.get("a") in byid and body.get("b") in byid:
                a, b = byid[body["a"]], byid[body["b"]]
                rel = lambda c: os.path.relpath(c["path"], a["shoot"])
                job = start_sync(a["shoot"], pair=(rel(a), float(body["ta"]), rel(b), float(body["tb"])))
            else:
                return self.send(400, b"{}")
            return self.send(200, json.dumps(job).encode())
        try:
            if path == "/api/clip/reject":
                out = LIB.reject(body["id"], body.get("q", ""), dry=body.get("dry", True))
            else:
                out = LIB.set_user(body["id"], body.get("tags"), body.get("favorite"), body.get("not"))
        except StopIteration:
            return self.send(404, b"{}")
        except OSError as e:  # NAS not reachable: can't save next to the footage
            return self.send(503, json.dumps({"error": str(e)}).encode())
        self.send(200, json.dumps(out).encode())

    def duplicates_post(self, path, body):
        def binned(items):  # as the Bin lists them (the apps read daysLeft: without it the reply looked failed)
            return [{**it, "daysLeft": trash.KEEP_DAYS} for it in items]

        """POST /api/dupes/scan   (look for duplicates again; GET /api/dupes says how far)
           POST /api/dupes/not {"id"}   (that group isn't the same video: don't show it again)
           POST /api/dupes/keep {"id", "keep"}   (move the group's other copies to the Bin)
           POST /api/dupes/keep_all {"keeps": {group id: path}}   (many groups at once: bin the other copies)
           POST /api/bin/restore {"id"}   (put a binned video back where it was)"""
        try:
            if path == "/api/dupes/scan":
                return self.send(200, json.dumps(start_dupes_scan()).encode())
            if path == "/api/dupes/not":
                dupes.not_duplicate(str(body["id"]))
                return self.send(200, b"{}")
            if path == "/api/dupes/keep":
                group = next((g for g in dupes.listing()["groups"] if g["id"] == body.get("id")), None)
                if group is None or not any(c["path"] == body.get("keep") for c in group["copies"]):
                    return self.send(404, json.dumps({"error": "That group or copy isn't there any more."}).encode())
                others = [c["path"] for c in group["copies"] if c["path"] != body["keep"]]
                moved, failed = trash.move_many(others, why={p: f"duplicate of {body['keep']}" for p in others})
                if failed and not moved:
                    raise failed[0][1]
                threading.Thread(target=reload_library, daemon=True).start()
                return self.send(200, json.dumps({"binned": binned(moved)}).encode())
            if path == "/api/dupes/keep_all":
                moved, failed = dupes.keep_all(body.get("keeps") or {}, body.get("prefer", "year"))
                return self.send(200, json.dumps({"binned": binned(moved),
                                                  "failed": [{"path": p, "error": str(e)} for p, e in failed]}).encode())
            if path == "/api/bin/restore":
                if "ids" in body:  # undo of a "move all"
                    return self.send(200, json.dumps({"restored": trash.restore_many(body["ids"])}).encode())
                it = trash.restore(str(body["id"]))
                return self.send(200, json.dumps({"restored": it}).encode())
        except FileExistsError as e:
            return self.send(409, json.dumps({"error": f"A file is already at {e}"}).encode())
        except (KeyError, OSError) as e:
            return self.send(503, json.dumps({"error": f"Couldn't do it: {e}"}).encode())
        return self.send(404, b"{}")

    def do_GET(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        if url.path == "/api/status":
            return self.send(200, json.dumps({**STATUS, "seconds": round(time.time() - STATUS["started"], 1),
                                              "nasSlow": nas.slow()}).encode())
        if loading(url.path):
            return self.send(503, json.dumps({"error": "starting", "status": STATUS}).encode())
        if url.path == "/":
            return self.send(200, (WEB / "index.html").read_bytes(), "text/html; charset=utf-8")
        if url.path == "/api/search":
            q, sf = qs.get("q", [""])[0], search_filters(qs)
            only, q = only_kind(q)  # "photos of Alex": photos only; "videos of …": videos only
            # The apps' switch (as on the Photos grid) wins over the words.
            kind = qs.get("kind", ["all"])[0]
            if kind in ("photo", "video", "screenshot"):
                only = kind
            if only == "photo":
                res = {"query": q, "visual": q, "results": [], "maybe": [], "sounds": [], "people": [],
                       "cameras": [], "favorites": False, "dateLabel": None}
            elif petlib.pet_filter(q)[0] is not None:
                res = pet_videos(q, sf)  # "Milo on the couch": the clips the cat is in
            else:
                res = LIB.search(q, sf)
            if only in ("video", "screenshot"):
                screen = only == "screenshot"
                for key in ("results", "maybe"):
                    res[key] = [c for c in res.get(key) or [] if media.is_screen_video(c) == screen]
            if only != "video":
                try:
                    shots = {"photo": False, "screenshot": True}.get(only)
                    res.update(photo_search(q, sf, (10000 if qs.get("mixed") else 2000) if only in ("photo", "screenshot") or qs.get("mixed") else PHOTO_RESULTS, shots))
                except Exception as e:  # photos never break the video search
                    print(f"photo search: {type(e).__name__}: {e}", flush=True)
            if sf.get("newest"):
                newest_first(res)
            res["only"] = only
            return self.send(200, json.dumps(res).encode())
        if url.path == "/api/facets":
            return self.send(200, json.dumps(LIB.facets()).encode())
        if url.path == "/api/folder":
            # ?id=<clip>: the other clips of its shoot, in recording order (the phone's "From this folder").
            ci = next((i for i, c in enumerate(LIB.clips) if c["id"] == qs.get("id", [""])[0]), None)
            if ci is None:
                return self.send(404, b"{}")
            return self.send(200, json.dumps(LIB.same_folder(ci)).encode())
        if url.path in ("/api/stream/index.m3u8", "/api/stream/seg.ts"):
            return self.send_stream(url.path.endswith(".ts"), qs)
        if url.path == "/api/people":
            # ?hidden=1: include the people hidden from the list.
            out = facelib.list_people(LIB, qs.get("hidden", [""])[0] == "1", PHOTOS)
            out["people"][0:0] = petlib.listed(PHOTOS, LIB)  # the pets first: few, and easy to miss among the people
            return self.send(200, json.dumps(out).encode())
        if url.path == "/api/people/merged":
            return self.send(200, json.dumps(facelib.merged_groups(LIB, qs.get("id", [""])[0], PHOTOS)).encode())
        if url.path == "/api/person":
            pid = qs.get("id", [""])[0]
            if pid.startswith("pet:"):
                return self.send(200, json.dumps({"id": pid, "name": pid[4:], "results": [], "faces": {}}).encode())
            return self.send(200, json.dumps(facelib.person(LIB, qs.get("id", [""])[0])).encode())
        if url.path.startswith("/pface/"):
            parts_ = unquote(url.path).split("/")[2:5]
            data = photo_face(*parts_) if len(parts_) == 3 else None
            if data is None:
                return self.send(404, b"not found", "text/plain")
            return self.send(200, data, "image/jpeg")
        if url.path.startswith("/face/"):
            data = facelib.face_crop(LIB, unquote(url.path), thumb_db)
            if data is None:
                return self.send(404, b"not found", "text/plain")
            return self.send(200, data, "image/jpeg")
        if url.path == "/api/sync_clues":
            ci = next((i for i, c in enumerate(LIB.clips) if c["id"] == qs.get("id", [""])[0]), None)
            if ci is None:
                return self.send(404, b"{}")
            return self.send(200, json.dumps(LIB.sync_clues(ci, qs.get("camera", [""])[0]) or {"votes": {}, "clues": []}).encode())
        if url.path in ("/api/transcript", "/api/transcript/status"):
            # ?id=<clip>: the saved transcript (+ job), or just the job (polled while it runs).
            c = next((c for c in LIB.clips if c["id"] == qs.get("id", [""])[0]), None)
            if c is None:
                return self.send(404, b"{}")
            out = transcript_out(c) if url.path == "/api/transcript" else transcript_job(c["id"])
            return self.send(200, json.dumps(out).encode())
        if url.path == "/api/corrections":
            # What the transcript corrections taught: rules, numbers, the Whisper prompt per language.
            rows = corrections.read_log()
            langs = sorted({r.get("language") for r in rows if r.get("language")})
            return self.send(200, json.dumps({"rules": corrections.read_rules(), "stats": corrections.stats(),
                                              "prompts": {l: corrections.vocabulary(rows, l) for l in langs},
                                              "file": str((corrections.library_dir() or Path("?")) / corrections.LOG_NAME)}).encode())
        if url.path == "/api/transcripts/todo":
            # Transcribed clips with no summary, or one older than a correction (?folder=&limit=).
            want = qs.get("folder", [""])[0].lower()
            n = int(qs.get("limit", ["20"])[0] or 20)
            out = []
            for c in LIB.clips:
                t = LIB.transcripts.get(c["id"])
                s = transcripts.summary_of(t)
                if t is None or (s and not s["stale"]) or (want and want not in c["folder"].lower()):
                    continue
                out.append({"id": c["id"], "name": c["name"], "folder": place(c["folder"]), "language": t["language"],
                            "duration": c["duration"], "stale": bool(s), "lines": len(t["segments"])})
            return self.send(200, json.dumps({"clips": out[:n], "total": len(out)}).encode())
        if url.path == "/api/sync_status":
            shoot = next((c["shoot"] for c in LIB.clips if c["id"] == qs.get("id", [""])[0]), "")
            return self.send(200, json.dumps(SYNC_JOBS.get(shoot, {"state": "idle"})).encode())
        if url.path == "/api/timeline":
            # ?shoot=<folder> (or ?id=<clip>: that clip's shoot)
            shoot = qs.get("shoot", [""])[0]
            if not shoot and (cid := qs.get("id", [""])[0]):
                shoot = next((c["shoot"] for c in LIB.clips if c["id"] == cid), "")
            return self.send(200, json.dumps(LIB.timeline(shoot)).encode())
        if url.path == "/api/same_moment":
            # The other angles: ?id=<clip>&t=<seconds into it>.
            ci = next((i for i, c in enumerate(LIB.clips) if c["id"] == qs.get("id", [""])[0]), None)
            if ci is None:
                return self.send(404, b"{}")
            return self.send(200, json.dumps({"clips": LIB.same_moment(ci, float(qs.get("t", ["0"])[0]))}).encode())
        if url.path == "/api/clip_by_path":
            # videofinder://open?path=...&t=... links (from Claude or anywhere): the clip with that file.
            # The path as given first; only clips with the same file name get their real path
            # resolved (doing it for every clip stats thousands of NAS folders: tens of seconds).
            raw = qs.get("path", [""])[0]
            want = os.path.normpath(raw)
            ci = next((i for i, c in enumerate(LIB.clips) if os.path.normpath(c["path"]) == want), None)
            if ci is None:
                real, name = os.path.realpath(raw), os.path.basename(raw)
                ci = next((i for i, c in enumerate(LIB.clips)
                           if os.path.basename(c["path"]) == name and os.path.realpath(c["path"]) == real), None)
            if ci is None:
                return self.send(404, b"{}")
            c = LIB.clips[ci]
            return self.send(200, json.dumps(LIB.summary(ci, c["frames"])).encode())
        if url.path == "/api/library":
            # For the settings page: each library folder with what's analyzed in it.
            roots = json.loads(ROOTS.read_text()) if ROOTS.exists() else []
            out = []
            for root in roots:
                mine = [c for c in LIB.clips if c["folder"] == root or c["folder"].startswith(root.rstrip("/") + "/")]
                out.append({"path": root, "online": bool(nas.cached(("isdir", root), lambda r=root: os.path.isdir(r), max_age=30)), "clips": len(mine),
                            "described": sum(1 for c in mine if c["captions"]),
                            "hours": round(sum(c["duration"] or 0 for c in mine) / 3600, 1),
                            "folders": len({c["folder"] for c in mine})})
            return self.send(200, json.dumps({"roots": out}).encode())
        if url.path == "/api/dupes":
            prefer = qs.get("prefer", ["year"])[0]
            return self.send(200, json.dumps({**dupes.listing(prefer), "scan": DUPES_JOB}).encode())
        if url.path == "/api/bin":
            return self.send(200, json.dumps({"items": trash.items(), "days": trash.KEEP_DAYS}).encode())
        if url.path == "/api/reload":
            # After an analysis step, or a folder added: re-read the folder indexes (from the NAS
            # when they changed there). Searching keeps working on the old copy meanwhile.
            n = reload_library()
            threading.Thread(target=reload_photos, daemon=True).start()  # new photo folders too
            return self.send(200, json.dumps({"clips": n}).encode())
        if url.path == "/api/random":
            # Something to look at when the search is empty. The app sends one seed per launch,
            # so the same set comes back when the search is cleared, and a new one next launch.
            rnd = random.Random(qs.get("seed", [""])[0])
            n = min(int(qs.get("n", ["24"])[0]), len(LIB.clips))
            pool = [i for i, c in enumerate(LIB.clips) if not c.get("live")]  # no Live Photo videos
            picks = rnd.sample(pool, min(n, len(pool)))
            out = [LIB.summary(ci, [rnd.choice(LIB.clips[ci]["frames"])]) for ci in picks]
            return self.send(200, json.dumps({"results": out}).encode())
        if url.path == "/api/photo":
            d = photo_details(qs.get("id", [""])[0])
            return self.send(200, json.dumps(d).encode()) if d else self.send(404, b"{}")
        if url.path == "/api/clip":
            ci = next((i for i, c in enumerate(LIB.clips) if c["id"] == qs.get("id", [""])[0]), None)
            if ci is None:
                return self.send(404, b"{}")
            return self.send(200, json.dumps({**LIB.details(ci), "frames": LIB.clips[ci]["frames"],
                                              "similar": LIB.similar(ci), "gps": place_of(LIB.clips[ci]["path"], LIB.clips[ci]["camera"], LIB.clips[ci]["date"]),
                                              "people": petlib.in_clip(LIB.clips[ci]["id"]) + facelib.in_clip(LIB, ci)}).encode())
        if url.path == "/api/reveal":
            c = next((c for c in LIB.clips if c["id"] == qs.get("id", [""])[0]), None)
            if c:
                subprocess.run(["open", "-R", c["path"]])
            return self.send(200, b"{}")
        if url.path == "/api/export":
            st = EXPORTS.status(qs.get("job", [""])[0])
            return self.send(200 if st else 404, json.dumps(st or {"error": "unknown job"}).encode())
        if url.path == "/api/export/source":
            c = next((c for c in LIB.clips if c["id"] == qs.get("id", [""])[0]), None)
            if c is None:
                return self.send(404, b"{}")
            return self.send(200, json.dumps(export.source(c)).encode())
        if url.path.startswith("/export/"):
            return self.send_export(url.path[len("/export/"):])
        if url.path == "/api/hidden/preview":
            # ?camera=&from=&to=: every photo and video a rule would hide, newest first (the confirm sheet).
            cam, a = qs.get("camera", [""])[0], qs.get("from", [""])[0][:10]
            b = (qs.get("to", [""])[0] or a)[:10]
            a, b = sorted([a, b])
            items = media.matching(LIB, PHOTOS, lambda camera, when: camera == cam and when is not None
                                   and a <= when[:10] <= b)
            return self.send(200, json.dumps({"items": items, "count": len(items)}).encode())
        if url.path == "/api/luts":
            return self.send(200, json.dumps(lut_settings()).encode())
        if url.path == "/api/hidden":
            # The hide rules, each with how many photos and videos it keeps out right now.
            rs = hidden.rules()
            vids, phs = media.hidden_refs(LIB, PHOTOS) if LIB is not None else (set(), set())
            out = []
            for r in rs:
                n = sum(1 for ci in vids if hidden.is_hidden(LIB.clips[ci].get("camera"),
                                                             media.video_when(LIB.clips[ci], []), [r]))
                n += sum(1 for pid in phs if hidden.is_hidden(PHOTOS.by_id[pid].get("camera"),
                                                              PHOTOS.by_id[pid]["date"], [r]))
                out.append({**r, "count": n})
            return self.send(200, json.dumps({"rules": out}).encode())
        if url.path == "/api/media/months":
            # The Photos timeline: ?kind=all|photo|video. Months newest first, "none" (no date) last.
            kind = qs.get("kind", ["all"])[0]
            return self.send(200, json.dumps({"months": media.months(LIB, PHOTOS, kind),
                                              "photosLoading": PHOTOS is None}).encode())
        if url.path == "/api/media/shoots":
            # ?kind=…: each month's items as runs of the same shoot (from dated folder names), in
            # grid order, for the date scrubber's bubble anywhere on the timeline.
            kind = qs.get("kind", ["all"])[0]
            return self.send(200, json.dumps({"shoots": media.shoots(LIB, PHOTOS, kind)}).encode())
        if url.path == "/api/media":
            # One month of the timeline (?month=2026-11&kind=…): photos and videos, newest first.
            items = media.month_items(LIB, PHOTOS, qs.get("month", [""])[0], qs.get("kind", ["all"])[0])
            return self.send(200, json.dumps({"items": items}).encode())
        if url.path in ("/api/map", "/api/map/items"):
            # The Map page (vf/mapview.py): ?kind=&from=&to=&sure=1&maybe=<days>&place=; items also &box=s,w,n,e.
            arg = lambda k: (qs.get(k, [""])[0] or None)
            f = dict(kind=arg("kind") or "all", day_from=arg("from"), day_to=arg("to"),
                     sure_only=arg("sure") == "1", place=arg("place"),
                     maybe_days=float(arg("maybe")) if arg("maybe") else None)
            if LIB is None:
                return self.send(503, b"{}")
            if url.path == "/api/map":
                return self.send(200, json.dumps({**mapview.points(LIB, PHOTOS, **f),
                                                  "photosLoading": PHOTOS is None}).encode())
            try:
                s, w, n, e = (float(x) for x in (arg("box") or "").split(","))
            except ValueError:
                return self.send(400, b"{}")
            return self.send(200, json.dumps(mapview.items(LIB, PHOTOS, s, w, n, e, **f)).encode())
        if url.path == "/api/media/item":
            # A photo by id (the phone server serves its Live Photo video from this).
            p = PHOTOS.by_id.get(qs.get("id", [""])[0]) if PHOTOS else None
            if p is None:
                return self.send(404, b"{}")
            return self.send(200, json.dumps(p).encode())
        if url.path == "/api/photo/full":
            # A photo as a JPEG for the phone's viewer (?id=&max=2048), made once and kept.
            p = PHOTOS.by_id.get(qs.get("id", [""])[0]) if PHOTOS else None
            if p is None:
                return self.send(404, b"{}")
            data = photo_full(p, int(qs.get("max", ["2048"])[0] or 2048))
            if data is None:
                return self.send(404, b"{}")
            return self.send_image(data)
        if url.path.startswith("/pthumb/"):
            parts_ = unquote(url.path).split("/")[2:4]
            data = photo_thumb(*parts_) if len(parts_) == 2 else None
            if data:
                return self.send_image(data)
            return self.send(404, b"not found", "text/plain")
        if url.path.startswith("/thumb/"):
            parts = unquote(url.path).split("/")[2:5]
            data = thumb_jpeg(*parts) if len(parts) == 3 else None
            if data:
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "max-age=86400")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                return self.wfile.write(data)
        self.send(404, b"not found", "text/plain")


if __name__ == "__main__":
    # Answer at once (GET /api/status says what's loading), the search model loads beside the
    # library, and the library comes from the local copies of the folder indexes: the watcher
    # checks the NAS for newer ones a few seconds after. A search typed meanwhile waits for the model.
    class Server(ThreadingHTTPServer):
        request_queue_size = 256  # the app asks for many thumbnails at once; queue them, don't refuse
        daemon_threads = True
    server = Server(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Video Finder: answering on http://localhost:{PORT}, loading", flush=True)

    def warm():
        t = time.time()
        model.embed_text(["warm up"])
        STATUS["model"] = True
        if STATUS["ready"]:
            STATUS["stage"] = "Ready"
        print(f"Video Finder: search model ready in {time.time() - t:.1f}s", flush=True)
        try:
            audio.embed_text(["warm up"])  # CLAP, for sound searches
        except Exception as e:
            print(f"Video Finder: sound model not loaded: {e}", flush=True)
    threading.Thread(target=warm, daemon=True).start()

    t0 = time.time()
    STATUS["stage"] = "Loading your library"
    # Folders that changed since last time load as saved too; the watcher refreshes them right
    # after (lib.stale), so the start never waits on reading indexes.
    lib = load_library(walk=False, pull=False, busy=True)
    STATUS.update(stage="Matching faces to people", clips=len(lib.clips), folders=len(lib.sources))
    facelib.apply_people(lib, force=True)
    EXPORTS = export.Jobs()
    STREAMS = stream.Streams()
    # The app stops the engine with SIGTERM: exit through atexit so the stream encoders stop too.
    atexit.register(STREAMS.stop_all)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    LIB = lib
    STATUS.update(ready=True, stage="Ready" if STATUS["model"] else "Loading the search model")
    print(f"Video Finder: {len(LIB.clips)} clips, {len(LIB.rows)} frames ready in {time.time() - t0:.1f}s"
          + (f", {len(LIB.stale)} folder(s) refreshed in the background" if LIB.stale else ""),
          flush=True)
    threading.Thread(target=watch, daemon=True).start()
    nas.watch(facelib.people_path)  # notices a NAS that stopped answering (nas.slow in /api/status)
    threading.Thread(target=empty_bin, daemon=True).start()

    def load_photos():
        global PHOTOS
        try:
            t = time.time()
            snap = load_photo_snapshot()
            if snap is not None:      # the photos as last time, in a second,
                snap.from_snapshot = True
                PHOTOS = snap
                library_changed()
                print(f"Video Finder: {len(snap.items)} photos from the saved snapshot in {time.time() - t:.1f}s", flush=True)
            else:
                reload_photos(pull=False)  # (no snapshot: the local copies first)
            reload_photos(pull=True)   # then what's new on the NAS
        except Exception as e:
            print(f"Video Finder: photos not loaded: {e}", flush=True)
    threading.Thread(target=load_photos, daemon=True).start()

    def warm_search():
        # The first search builds per-caption word caches (~2 s): do it now, not on your first one.
        while not STATUS["model"]:
            time.sleep(0.2)
        t = time.time()
        try:
            LIB.search("sunset on the beach", search_filters({}))
        except Exception as e:
            print(f"Video Finder: warm-up search failed: {e}", flush=True)
        print(f"Video Finder: search warmed up in {time.time() - t:.1f}s", flush=True)
    threading.Thread(target=warm_search, daemon=True).start()
    while True:  # the server runs in its thread; keep the process (and its signal handler) here
        time.sleep(3600)
