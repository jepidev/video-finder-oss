"""People in the search engine: the faces of every folder index, who they are (vf.people), and
the /api/people endpoints. Kept apart from server.py so the engine only calls in at a few places.

Faces load with the library (they're in each folder's saved part); who each face is gets worked out
after loading, from the library's people file, and again whenever that file changes. A name, a
merge or a "not this person" from the app is a small write to that file.
"""
import io
import json
import os
import re
import sqlite3
import threading
import unicodedata
from pathlib import Path
from urllib.parse import quote

import numpy as np

from . import nas, people, store

_LOCK = threading.Lock()


VERSION = 1  # what a saved library part holds of faces (vf.parts)


def load_folder(db, local: Path, clips: list):
    """Faces of one folder index whose clips are `clips` -> (rows, float16 fingerprints). A row is
    (clip index in `clips`, frame idx, face n, box, good, stem, cid); vf.parts rebases the clip index."""
    try:
        rows = db.execute("SELECT clip_id, idx, n, x, y, w, h, quality, emb FROM faces").fetchall()
    except sqlite3.OperationalError:  # folder not looked at for faces yet
        return [], np.zeros((0, 512), np.float16)
    by_cid = {int(c["id"].rsplit(":", 1)[1]): ci for ci, c in enumerate(clips)}
    out, embs = [], []
    for cid, idx, n, x, y, w, h, q, emb in rows:
        ci = by_cid.get(cid)
        if ci is None or idx >= len(clips[ci]["frames"]):
            continue
        out.append((ci, idx, n, (x, y, w, h), q == "good", local.stem, cid))
        embs.append(np.frombuffer(emb, np.float16))
    return out, (np.stack(embs) if embs else np.zeros((0, 512), np.float16))


def people_path() -> Path | None:
    roots = json.loads(store.CACHE.parent.joinpath("roots.json").read_text()) \
        if store.CACHE.parent.joinpath("roots.json").exists() else []
    try:
        return people.library_root(roots) / people.FILE_NAME
    except ValueError:
        return None


def _stamp(path):
    """Never waits long on the NAS: a slow NAS keeps the people known last."""
    return nas.cached(("stat", str(path)), lambda: nas.signature(path))


def face_key(lib, i, base: Path) -> str:
    ci, idx, n = lib.face_rows[i][:3]
    c = lib.clips[ci]
    return people.face_key(os.path.relpath(c["folder"], base), c["name"], idx, n)


def apply_people(lib, force=False):
    """Work out who every face is from the people file (cheap; again when the file changed)."""
    path = people_path()
    stamp = _stamp(path)
    if not force and getattr(lib, "people_stamp", None) == stamp and hasattr(lib, "face_person"):
        return
    with _LOCK:
        data = people.load(path) if path else people.empty()
        rows = getattr(lib, "face_rows", [])
        base = path.parent if path else Path("/")
        keys = [face_key(lib, i, base) for i in range(len(rows))] if data["not"] else None
        emb = lib.face_emb.astype(np.float32) if len(rows) else np.zeros((0, 512), np.float32)
        emb /= np.linalg.norm(emb, axis=1, keepdims=True).clip(1e-6) if len(emb) else 1
        good = np.array([r[4] for r in rows], bool)
        who = people.assign(emb, good, data, keys)
        clips = {}
        for i, pid in enumerate(who):
            if pid is not None:
                ci, idx = rows[i][:2]
                clips.setdefault(pid, {}).setdefault(ci, []).append(i)
        lib.face_person, lib.person_clips, lib.people_data, lib.people_stamp = who, clips, data, stamp
        lib.people_path = path


def apply_photo_people(photos, lib):
    """Who every photo face is, from the same people file as the videos (after apply_people)."""
    if photos is None or lib is None:
        return
    apply_people(lib)
    stamp = getattr(lib, "people_stamp", None)
    if photos.people_stamp == stamp and hasattr(photos, "person_photos"):
        return
    with _LOCK:
        data = lib.people_data
        path = getattr(lib, "people_path", None)
        base = path.parent if path else Path("/")
        rows = photos.face_rows
        keys = [people.face_key(os.path.relpath(photos.items[r[0]]["folder"], base), photos.items[r[0]]["name"], 0, r[1])
                for r in rows] if data["not"] else None
        emb = photos.face_emb.astype(np.float32) if len(rows) else np.zeros((0, 512), np.float32)
        emb /= np.linalg.norm(emb, axis=1, keepdims=True).clip(1e-6) if len(emb) else 1
        who = people.assign(emb, np.array([r[3] for r in rows], bool), data, keys)
        by = {}
        for i, pid in enumerate(who):
            if pid is not None:
                by.setdefault(pid, {}).setdefault(rows[i][0], []).append(i)
        photos.face_person, photos.person_photos, photos.people_stamp = who, by, stamp


def photo_face_url(photos, i) -> str:
    pi, n, _, _, stem, rid = photos.face_rows[i]
    return f"/pface/{stem}/{rid}/{n}"


def _fold(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


# Name parts too common to stand for a person on their own.
NOT_A_NAME = {"de", "du", "des", "la", "le", "les", "van", "von", "der", "di", "da", "st", "ste", "jr", "sr"}


def names(lib) -> dict:
    """Lower-case name -> person ids, for the named groups. A part of a name counts too
    ("marie-claire" -> Marie-Claire Dupont, and any other Marie-Claire)."""
    data = getattr(lib, "people_data", None) or people.empty()
    out = {}
    for pid, p in data["people"].items():
        if not p.get("name") or pid in data["merged"]:
            continue
        for n in aliases(p["name"]):
            out.setdefault(_fold(n).strip(), set()).add(pid)  # the whole name or nickname, even "Me"
            words = _fold(n).split()
            for i in range(len(words)):
                for j in range(i + 1, len(words) + 1):
                    part = " ".join(words[i:j])
                    if len(part) >= 3 and part not in NOT_A_NAME:
                        out.setdefault(part, set()).add(pid)
            for w in words:  # "anne" finds Marie-Claire too
                for piece in w.split("-") if "-" in w else []:
                    if len(piece) >= 3 and piece not in NOT_A_NAME:
                        out.setdefault(piece, set()).add(pid)
    return out


def aliases(name: str) -> list:
    """A name and its nicknames: "Jordan (Me, JJ)" is found as itself, as "Jordan",
    and as "Me" or "JJ" (so "me in a car" searches Jordan's clips)."""
    out = [name]
    m = re.match(r"\s*(.*?)\s*\((.*)\)\s*$", name)
    if m:
        out += [m.group(1)] + [a.strip() for a in re.split(r"[,/]| or ", m.group(2))]
    return [a for a in out if a]


def person_filter(lib, q: str):
    """Named people in the search ("Alex at the beach") -> ({person id: {clip index: [face rows]}},
    the search without the names). (None, q) when no name is in it."""
    apply_people(lib)
    known = names(lib)
    found, rest = {}, q
    # person:<id> = an unnamed group (the People page's link to its clips).
    for m in list(re.finditer(r"\bperson:(\w+)", rest)):
        pid = people.resolve(lib.people_data, m.group(1))
        found[pid] = lib.person_clips.get(pid, {})
    rest = re.sub(r"\bperson:\w+", " ", rest).strip()
    # group:<id> = one merged group alone (Merged… → see only this group).
    for m in list(re.finditer(r"\bgroup:(\w+)", rest)):
        found["group:" + m.group(1)] = group_clips(lib, m.group(1))
    rest = re.sub(r"\bgroup:\w+", " ", rest).strip()
    # Longest first, so "marie-claire dupont" is her alone before "marie-claire" would match others.
    for name in sorted(known, key=len, reverse=True):
        rx = re.compile(r"(?<![\w-])" + re.escape(name) + r"(?:'s|’s)?(?![\w-])", re.I)
        m = rx.search(_fold(rest))
        if m:
            pids = sorted(known[name])
            if len(pids) == 1:
                found[pids[0]] = lib.person_clips.get(pids[0], {})
            else:  # several people go by that name: clips with any of them
                merged = {}
                for pid in pids:
                    for ci, faces in lib.person_clips.get(pid, {}).items():
                        merged.setdefault(ci, []).extend(faces)
                found["|".join(pids)] = merged
            rest = (rest[:m.start()] + " " + rest[m.end():]).strip()
    if not found:
        return None, q
    rest = re.sub(r"^(?:and|with|&|et|avec)\s+|\s+(?:and|with|&|et|avec)$", "", re.sub(r"\s+", " ", rest).strip(), flags=re.I)
    if rest.lower() in ("and", "with", "&", "et", "avec"):  # only names, joined: "Jordan and Alex"
        rest = ""
    return found, rest


def _own_faces(data, gid: str, face_idx: list, emb) -> list:
    """Of a person's faces, those that look most like this one merged group (each face goes to
    the closest of the person's groups, by their own centroids)."""
    top = people.resolve(data, gid)
    groups = [top] + people.merged_into(data, top)
    C, owner = [], []
    for g in groups:
        for c in data["people"].get(g, {}).get("centroids", []):
            C.append(people.unpack(c)); owner.append(g)
    if not C or not face_idx or emb is None:
        return []
    C = np.stack(C).astype(np.float32)
    C /= np.linalg.norm(C, axis=1, keepdims=True).clip(1e-6)
    e = emb[face_idx].astype(np.float32)
    e /= np.linalg.norm(e, axis=1, keepdims=True).clip(1e-6)
    best = np.argmax(e @ C.T, axis=1)
    return [i for i, b in zip(face_idx, best) if owner[b] == str(gid)]


def group_clips(lib, gid: str) -> dict:
    """{clip index: [face rows]} of one merged group only (the Merged… list's "see this group")."""
    apply_people(lib)
    data = lib.people_data
    top = people.resolve(data, gid)
    byclip = lib.person_clips.get(top, {})
    rows = [i for v in byclip.values() for i in v]
    out = {}
    for i in _own_faces(data, str(gid), rows, getattr(lib, "face_emb", None)):
        out.setdefault(lib.face_rows[i][0], []).append(i)
    return out


def group_photos(photos, lib, gid: str) -> dict:
    """{photo index: [face rows]} of one merged group only."""
    if photos is None:
        return {}
    apply_photo_people(photos, lib)
    data = lib.people_data
    top = people.resolve(data, gid)
    byphoto = getattr(photos, "person_photos", {}).get(top, {})
    rows = [i for v in byphoto.values() for i in v]
    out = {}
    for i in _own_faces(data, str(gid), rows, getattr(photos, "face_emb", None)):
        out.setdefault(photos.face_rows[i][0], []).append(i)
    return out


def clips_with(found: dict) -> set:
    """Clips where every named person appears."""
    sets = [set(v) for v in found.values()]
    return set.intersection(*sets) if sets else set()


def person_rows(lib, found: dict) -> np.ndarray:
    """Search rows (frames) where one of the named people is seen."""
    mark = np.zeros(len(lib.rows), bool)
    for byclip in found.values():
        for ci, faces in byclip.items():
            for i in faces:
                fi = lib.face_rows[i][1]
                if fi < len(lib.clips[ci]["frames"]):
                    mark[lib.row_index[ci] + fi] = True
    return mark


def person_results(lib, found: dict, keep) -> list:
    """Only names typed: their clips, most faces first, leading with the frames they're in."""
    out = []
    hits = clips_with(found)
    def count(ci):
        return sum(len(v.get(ci, [])) for v in found.values())
    for ci in sorted(hits, key=lambda ci: (-count(ci), lib.clips[ci]["date"] or "")):
        if not keep[ci]:
            continue
        fis = sorted({lib.face_rows[i][1] for v in found.values() for i in v.get(ci, [])})
        frames = [{**lib.clips[ci]["frames"][fi], "why": ["person"]} for fi in fis[:6]]
        out.append({**lib.summary(ci, frames), "group": "match"})
    return out


# ---------------------------------------------------------------- endpoints

def _sample(lib, faces) -> int:
    """The face to show for a group: a good, big one."""
    def size(i):
        r = lib.face_rows[i]
        return (r[4], r[3][2])
    return max(faces, key=size)


def face_url(lib, i) -> str:
    ci, idx, n, box, good, stem, cid = lib.face_rows[i]
    return f"/face/{quote(stem)}/{cid}/{idx}/{n}"


def in_clip(lib, ci: int) -> list:
    """The people seen in one clip (the clip page's People row): most faces first, hidden left out."""
    apply_people(lib)
    out = []
    for pid, byclip in lib.person_clips.items():
        faces = byclip.get(ci)
        p = lib.people_data["people"].get(pid, {})
        if not faces or p.get("hidden"):
            continue
        best = max(faces, key=lambda i: (lib.face_rows[i][4], lib.face_rows[i][3][2]))  # a good, big face
        out.append({"id": pid, "name": p.get("name"), "face": face_url(lib, best), "faces": len(faces)})
    out.sort(key=lambda p: (p["name"] is None, -p["faces"]))
    return out


def list_people(lib, hidden: bool = False, photos=None) -> dict:
    """Hidden people are left out unless `hidden` (the list's \"Show hidden\"). With `photos`
    (vf.photos.Photos), their photos count too, and people seen only in photos are listed."""
    apply_people(lib)
    apply_photo_people(photos, lib)
    data = lib.people_data
    in_photos = getattr(photos, "person_photos", {}) if photos is not None else {}
    out, n_hidden = [], 0
    for pid in set(lib.person_clips) | set(in_photos):
        byclip = lib.person_clips.get(pid, {})
        byphoto = in_photos.get(pid, {})
        p = data["people"].get(pid, {})
        if pid in data["merged"]:
            continue
        if p.get("hidden"):
            n_hidden += 1
            if not hidden:
                continue
        faces = [i for v in byclip.values() for i in v]
        best = sorted(faces, key=lambda i: (not lib.face_rows[i][4], -lib.face_rows[i][3][2]))
        # A few faces from different clips (then photos), for the "is this the same person?" look.
        samples, seen = [], set()
        for i in best:
            if lib.face_rows[i][0] not in seen:
                seen.add(lib.face_rows[i][0])
                samples.append(face_url(lib, i))
            if len(samples) == 6:
                break
        pfaces = [i for v in byphoto.values() for i in v]
        pbest = sorted(pfaces, key=lambda i: (not photos.face_rows[i][3], -photos.face_rows[i][2][2]))
        for i in pbest[:6 - len(samples)]:
            samples.append(photo_face_url(photos, i))
        face = face_url(lib, best[0]) if best else photo_face_url(photos, pbest[0]) if pbest else None
        if face is None:
            continue
        out.append({"id": pid, "name": p.get("name"), "faces": len(faces) + len(pfaces), "clips": len(byclip),
                    "photos": len(byphoto), "face": face, "samples": samples, "hidden": bool(p.get("hidden"))})
    out.sort(key=lambda p: (p["name"] is None, -(p["clips"] + p["photos"] / 10), -p["faces"]))
    return {"people": out, "file": str(lib.people_path) if lib.people_path else None,
            "faces": len(lib.face_rows) + (len(photos.face_rows) if photos is not None else 0), "hidden": n_hidden}


def person(lib, pid: str) -> dict:
    apply_people(lib)
    pid = people.resolve(lib.people_data, pid)
    byclip = lib.person_clips.get(pid, {})
    p = lib.people_data["people"].get(pid, {})
    keep = np.ones(len(lib.clips), bool)
    res = person_results(lib, {pid: byclip}, keep)
    faces = {}
    for ci, fs in byclip.items():
        faces[lib.clips[ci]["id"]] = [{"face": face_url(lib, i), "key": face_url(lib, i).split("/face/")[1],
                                       "good": lib.face_rows[i][4]} for i in fs[:12]]
    return {"id": pid, "name": p.get("name"), "results": res, "faces": faces}


def merged_groups(lib, pid: str, photos=None) -> dict:
    """GET /api/people/merged?id=: the groups merged into this person, each with the face of
    theirs that looks most like that group (to recognise a wrong merge) and its face count."""
    apply_people(lib)
    data = lib.people_data
    pid = people.resolve(data, pid)
    faces = [i for v in lib.person_clips.get(pid, {}).values() for i in v]
    pfaces = []
    if photos is not None:
        apply_photo_people(photos, lib)
        pfaces = [i for v in getattr(photos, "person_photos", {}).get(pid, {}).values() for i in v]
    out = []
    for gid in people.merged_into(data, pid):
        C = [people.unpack(c) for c in data["people"].get(gid, {}).get("centroids", [])]  # this group's own
        face = None
        if C:
            C = np.stack(C).astype(np.float32)
            C /= np.linalg.norm(C, axis=1, keepdims=True).clip(1e-6)
            best = (-2.0, None)
            for rows, emb, url in ((faces, getattr(lib, "face_emb", None), lambda i: face_url(lib, i)),
                                   (pfaces, getattr(photos, "face_emb", None), lambda i: photo_face_url(photos, i))):
                if not rows or emb is None:
                    continue
                e = emb[rows].astype(np.float32)
                e /= np.linalg.norm(e, axis=1, keepdims=True).clip(1e-6)
                sims = (e @ C.T).max(axis=1)
                k = int(np.argmax(sims))
                if sims[k] > best[0]:
                    best = (float(sims[k]), url(rows[k]))
            face = best[1]
        g = data["people"][gid]
        out.append({"id": gid, "name": g.get("name"), "faces": g.get("faces", 0), "face": face})
    out.sort(key=lambda g: -g["faces"])
    return {"id": pid, "groups": out}


def _edit(lib, fn, reassign=True, photos=None):
    """Read the file fresh (another Mac may have written it), change it, save, re-apply.
    reassign=False for edits that don't change who a face is (a name, hidden): the new file is
    taken as is, without matching every face again (that takes seconds on a big library)."""
    path = people_path()
    if path is None:
        raise OSError("no library folder")
    with _LOCK:
        data = people.load(path)
        out = fn(data)
        people.save(path, data)
        if not reassign and hasattr(lib, "face_person") and getattr(lib, "people_path", None) == path:
            old = getattr(lib, "people_stamp", None)
            stamp = nas.signature(path)
            nas.forget(("stat", str(path)))
            lib.people_data, lib.people_stamp = data, stamp
            if photos is not None and getattr(photos, "people_stamp", None) == old:
                photos.people_stamp = stamp
            return out
    apply_people(lib, force=True)
    return out


def _face_index(lib, ref: str):
    """'<stem>/<cid>/<idx>/<n>' -> face row."""
    stem, cid, idx, n = ref.strip("/").split("/")[-4:]
    want = (stem, int(cid), int(idx), int(n))
    for i, r in enumerate(lib.face_rows):
        if (r[5], r[6], r[1], r[2]) == want:
            return i
    raise KeyError(ref)


def post(lib, path: str, body: dict, photos=None):
    """POST /api/people/name {"id", "name"}, /hide {"id", "hidden"}, /merge {"ids"}, /split {"face", "id"?, "new"?}"""
    if path == "/api/people/name":
        _edit(lib, lambda d: people.name(d, body["id"], body.get("name", "")), reassign=False, photos=photos)
        return {"ok": True}
    if path == "/api/people/hide":  # {"id" or "ids": [...], "hidden": bool}
        ids = body["ids"] if "ids" in body else [body["id"]]
        if not isinstance(ids, list) or not ids:
            raise ValueError("ids must be a non-empty list")
        hidden = bool(body.get("hidden", True))

        def hide_all(d):
            for pid in ids:
                people.hide(d, str(pid), hidden)

        # One read and one save for the whole selection; who each face is doesn't change.
        _edit(lib, hide_all, reassign=False, photos=photos)
        return {"ok": True, "count": len(ids)}
    if path == "/api/people/merge":
        return {"id": _edit(lib, lambda d: people.merge(d, body["ids"]))}
    if path == "/api/people/unmerge":  # {"ids": [...]}: those groups become their own people again
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids:
            raise ValueError("ids must be a non-empty list")
        return {"ids": _edit(lib, lambda d: people.unmerge(d, ids))}
    if path == "/api/people/split":
        # "Not this person" on one face; with "new": true it starts its own group.
        i = _face_index(lib, body["face"])
        pid = body.get("id") or lib.face_person[i]
        key = face_key(lib, i, people_path().parent)
        if body.get("new"):
            emb = lib.face_emb[i].astype(np.float32)
            return {"id": _edit(lib, lambda d: people.split(d, key, pid, emb))}
        _edit(lib, lambda d: people.not_person(d, key, pid))
        return {"ok": True}
    return None


def face_crop(lib, ref: str, thumb_db) -> bytes | None:
    """GET /face/<stem>/<cid>/<idx>/<n>: the face cut from its thumbnail, a little margin around."""
    from PIL import Image, ImageOps
    from . import luts
    try:
        i = _face_index(lib, ref)
    except (KeyError, ValueError):
        return None
    ci, idx, n, (x, y, w, h), good, stem, cid = lib.face_rows[i]
    row = thumb_db(lib.dbs[stem]).execute("SELECT thumb FROM frames WHERE clip_id=? AND idx=?", (cid, idx)).fetchone()
    if not row:
        return None
    data = row[0]
    lut = lib.thumb_luts.get(f"{stem}:{cid}")
    if lut:
        try:
            data = luts.jpeg(data, lut)
        except Exception:
            pass
    im = Image.open(io.BytesIO(data)).convert("RGB")
    W, H = im.size
    # A square around the face, slid back inside the picture near its edges (no white padding).
    side = min(max(w * W, h * H) * 1.6, W, H)
    cx, cy = (x + w / 2) * W, (y + h / 2) * H
    left = min(max(cx - side / 2, 0), W - side)
    top = min(max(cy - side / 2, 0), H - side)
    im = im.crop((int(left), int(top), int(left + side), int(top + side))).resize((160, 160), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=88)
    return buf.getvalue()
