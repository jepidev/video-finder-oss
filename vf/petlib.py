"""The pets vf.pets sorted (".videofinder-pets.json" beside the people file, so every Mac sees them):
listed on the People page and found by name in search ("Milo on the couch").

"not": {"Name": [clip or photo id, ...]} in the same file: "that's not Milo", said on the clip or
photo page. Those are left out wherever the file is read, and kept when vf.pets writes it again."""
import json
import os
import re
import threading

from . import facelib

FILE_NAME = ".videofinder-pets.json"
_LOCK = threading.Lock()
_CACHE = {"path": None, "stamp": None, "data": {}, "videos": {}, "not": {}}


def path():
    p = facelib.people_path()
    return p.parent / FILE_NAME if p else None


def load(videos: bool = False) -> dict:
    """{"Name": [{"photo": "p:<stem>:<id>", "box": [x, y, w, h], "date": ...}, ...]} (newest first);
    with `videos`, {"Name": [{"clip": "<stem>:<id>", "frames": [idx, ...], "date": ...}]}."""
    p = path()
    if p is None:
        return {}
    try:
        st = os.stat(p)
    except OSError:
        return {}
    stamp = (str(p), st.st_mtime, st.st_size)
    with _LOCK:
        if _CACHE["stamp"] != stamp:
            try:
                raw = json.loads(p.read_text())
            except (OSError, ValueError):
                raw = {}
            nots = {n: set(ids) for n, ids in raw.get("not", {}).items()}
            _CACHE["data"] = {n: [r for r in rows if r["photo"] not in nots.get(n, ())]
                              for n, rows in raw.get("pets", {}).items()}
            _CACHE["videos"] = {n: [h for h in hits if h["clip"] not in nots.get(n, ())]
                                for n, hits in raw.get("videos", {}).items()}
            _CACHE["not"] = nots
            _CACHE["stamp"] = stamp
        return _CACHE["videos" if videos else "data"]


def _read(target) -> dict:
    try:
        return json.loads(target.read_text())
    except (OSError, ValueError):
        return {}


def save(target, pets: dict, videos: dict | None = None):
    """The sorting's results; the "not this cat" list already in the file stays."""
    with _LOCK:
        nots = _read(target).get("not", {})
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, "pets": pets, "videos": videos or {}, "not": nots}))
        tmp.replace(target)


def not_this(name: str, item_id: str) -> bool:
    """"That's not <name>" for a clip id or a photo id ("p:…"): out of that cat's lists for good."""
    target = path()
    if target is None:
        return False
    with _LOCK:
        raw = _read(target)
        if name not in raw.get("pets", {}) and name not in raw.get("videos", {}):
            return False
        ids = raw.setdefault("not", {}).setdefault(name, [])
        if item_id not in ids:
            ids.append(item_id)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(raw))
        tmp.replace(target)
        _CACHE["stamp"] = None  # read again
    return True


def pet_filter(q: str):
    """Pet names in a search -> ({name: set of photo ids}, the search without them); (None, q) if none."""
    pets = load()
    found, rest = {}, q
    for name in sorted(pets, key=len, reverse=True):
        rx = re.compile(r"(?<![\w-])" + re.escape(facelib._fold(name)) + r"(?:'s|’s)?(?![\w-])", re.I)
        m = rx.search(facelib._fold(rest))
        if m:
            found[name] = {r["photo"] for r in pets[name]}
            rest = (rest[:m.start()] + " " + rest[m.end():]).strip()
    if not found:
        return None, q
    rest = re.sub(r"^(?:and|with|&|et|avec)\s+|\s+(?:and|with|&|et|avec)$", "", re.sub(r"\s+", " ", rest).strip(), flags=re.I)
    if rest.lower() in ("and", "with", "&", "et", "avec"):
        rest = ""
    return found, rest


def face_url(r: dict, k: int) -> str:
    _, stem, rid = r["photo"].split(":")
    return f"/pface/{stem}/{rid}/pet{k}"


def box(stem: str, rid: str, n: str):
    """The cat's box for a /pface/<stem>/<id>/pet<k> picture."""
    k = int(n[3:])
    want = f"p:{stem}:{rid}"
    for rows in load().values():
        for r in rows:
            if r["photo"] == want and r.get("k", 0) == k:
                return r["box"]
    return None


def _best_face(rows) -> str:
    """The pet's picture: its most certain photo (the People page shows the same one)."""
    r = max(rows, key=lambda r: r.get("p", 0))
    return face_url(r, r.get("k", 0))


def in_clip(clip_id: str) -> list:
    """The pets in one clip, for the clip page's People row (same shape as facelib.in_clip)."""
    pets, out = load(), []
    for name, hits in load(videos=True).items():
        h = next((h for h in hits if h["clip"] == clip_id), None)
        if h and pets.get(name):
            out.append({"id": "pet:" + name, "name": name, "face": _best_face(pets[name]),
                        "faces": len(h.get("frames") or [0]), "pet": True})
    return sorted(out, key=lambda p: -p["faces"])


def in_photo(photo_id: str) -> tuple:
    """The pets in one photo: (People row entries, boxes for the names shown on hover)."""
    people, boxes = [], []
    for name, rows in load().items():
        here = [r for r in rows if r["photo"] == photo_id]
        if not here:
            continue
        best = max(here, key=lambda r: r.get("p", 0))
        people.append({"id": "pet:" + name, "name": name, "face": face_url(best, best.get("k", 0)),
                       "faces": len(here), "pet": True})
        for r in here:
            x, y, w, h = r["box"]
            boxes.append({"x": round(x, 4), "y": round(y, 4), "w": round(w, 4), "h": round(h, 4),
                          "id": "pet:" + name, "name": name})
    return people, boxes


def listed(photos, lib=None) -> list:
    """The pets as People entries: their photos, and the clips of the library they're in."""
    out = []
    ids = getattr(photos, "by_id", {}) if photos is not None else {}
    clip_ids = {c["id"] for c in lib.clips} if lib is not None else set()
    vids = load(videos=True)
    for name, rows in load().items():
        rows = [r for r in rows if r["photo"] in ids] or rows
        if not rows:
            continue
        best = sorted(rows, key=lambda r: -r.get("p", 0))
        samples = []
        step = max(1, len(rows) // 6)
        for r in rows[::step][:6]:
            samples.append(face_url(r, r.get("k", 0)))
        clips = sum(1 for h in vids.get(name, []) if h["clip"] in clip_ids)
        out.append({"id": "pet:" + name, "name": name, "faces": len(rows), "clips": clips,
                    "photos": len({r["photo"] for r in rows}), "face": face_url(best[0], best[0].get("k", 0)),
                    "samples": samples, "hidden": False, "pet": True})
    return out
