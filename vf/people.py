"""The people found in the footage, for the whole library: one small JSON file at the library root
on the NAS (`.videofinder-people.json`), so every Mac sees the same groups and names.

  {"version": 1, "model": "buffalo_l", "roots": [...], "next": 42,
   "people": {"7": {"name": "Alex", "centroids": [<base64 float16 x 512>, ...], "faces": 312, "clips": 40}},
   "merged": {"12": "7"},                  # merged group -> the group it joined
   "not": {"<face key>": ["7"]}}            # "not this person" on single faces

Faces themselves stay in each folder's index (`faces` table, see vf.faces). A face belongs to the
person with the closest centroid when it's close enough (`assign`), so a merge, a name or a
"not this person" is a small change to this file, never a rewrite of the folder indexes.
Group ids never change once given: re-running the grouping adds faces to existing groups.

This module is pure (no models): the engine, the MCP server and the tests import it.
"""
import base64
import json
import os
import time
from pathlib import Path

import numpy as np

FILE_NAME = ".videofinder-people.json"
VERSION = 1
# Cosine similarity of a face (ArcFace, buffalo_l) to a group centroid, calibrated on the user's
# footage (see vf.faces): same person 0.45-0.8, different people under 0.35.
JOIN = 0.45
# Faces flagged "needs closer look" join a group only when clearly closer to it than to any other.
JOIN_LOW = 0.50
MARGIN_LOW = 0.10


def face_key(folder_rel: str, file: str, idx: int, n: int) -> str:
    """Stable name of one face across runs and Macs: folder (relative to the library root), file,
    frame number, face number in that frame."""
    return f"{folder_rel}|{file}|{idx}|{n}"


def pack(v: np.ndarray) -> str:
    return base64.b64encode(np.asarray(v, np.float16).tobytes()).decode()


def unpack(s: str) -> np.ndarray:
    v = np.frombuffer(base64.b64decode(s), np.float16).astype(np.float32)
    return v / (np.linalg.norm(v) or 1)


def empty() -> dict:
    return {"version": VERSION, "model": "buffalo_l", "roots": [], "next": 1, "people": {}, "merged": {}, "not": {}}


_ROOT = {}


def library_root(roots) -> Path:
    """Where the people file lives: VF_PEOPLE_DIR, else the nearest folder above the roots that has
    one, else the folder all roots share (e.g. Photos/ for Photos/2022 ... Photos/2026). A single
    year root is its own folder's child, so its parent is used then."""
    if os.environ.get("VF_PEOPLE_DIR"):
        return Path(os.environ["VF_PEOPLE_DIR"])
    roots = [str(Path(r)) for r in roots if r]
    if not roots:
        raise ValueError("no library roots")
    key = tuple(sorted(roots))
    if key in _ROOT:
        return _ROOT[key]  # found before: no NAS checks on every request
    base = Path(os.path.commonpath(roots))
    for p in (base, *list(base.parents)[:2]):
        if (p / FILE_NAME).exists():
            _ROOT[key] = p
            return p
    return base.parent if len(set(roots)) == 1 else base


def load(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return empty()
    return {**empty(), **data}


def save(path: Path, data: dict):
    """Replace the file in one rename (it lives on the NAS)."""
    path = Path(path)
    data = {**data, "updated": time.time()}
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    tmp.replace(path)


def resolve(data: dict, pid) -> str:
    """Follow merges to the group that's still there."""
    pid, seen = str(pid), set()
    while pid in data["merged"] and pid not in seen:
        seen.add(pid)
        pid = str(data["merged"][pid])
    return pid


def centroids(data: dict):
    """(matrix of all centroids, person id for each row), merged groups pooled under their target."""
    vecs, owner = [], []
    for pid, p in data["people"].items():
        for c in p.get("centroids", []):
            vecs.append(unpack(c))
            owner.append(resolve(data, pid))
    if not vecs:
        return np.zeros((0, 512), np.float32), []
    return np.stack(vecs), owner


def assign(emb: np.ndarray, good: np.ndarray, data: dict, keys=None) -> list:
    """Person id (or None) for each face. emb: (n, 512) normalized; good: (n,) bool.
    A good face joins the closest group above JOIN; a low-quality one needs JOIN_LOW and to be
    MARGIN_LOW closer to that group than to the next one."""
    C, owner = centroids(data)
    out = [None] * len(emb)
    if not len(C) or not len(emb):
        return out
    people = sorted(set(owner))
    index = {p: i for i, p in enumerate(people)}
    col = np.array([index[p] for p in owner], np.intp)
    # Centroid columns grouped by person, so each person's best centroid is one reduceat.
    order_c = np.argsort(col, kind="stable")
    C, col = C[order_c], col[order_c]
    starts = np.flatnonzero(np.r_[True, col[1:] != col[:-1]])
    good = np.asarray(good, bool)
    for s in range(0, len(emb), 20000):
        sims = np.asarray(emb[s:s + 20000], np.float32) @ C.T
        per = np.maximum.reduceat(sims, starts, axis=1)  # (n, people), columns in person order
        if per.shape[1] > 1:
            top2 = np.argpartition(-per, 1, axis=1)[:, :2]
            v = np.take_along_axis(per, top2, axis=1)
            first = np.argmax(v, axis=1)
            best = top2[np.arange(len(per)), first]
            b = v[np.arange(len(per)), first]
            second = v[np.arange(len(per)), 1 - first]
        else:
            best = np.zeros(len(per), np.intp)
            b = per[:, 0]
            second = np.full(len(per), -1.0, np.float32)
        g = good[s:s + len(per)]
        ok = np.where(g, b >= JOIN, (b >= JOIN_LOW) & (b - second >= MARGIN_LOW))
        for i in np.flatnonzero(ok):
            pid = people[best[i]]
            if keys is not None and pid in data["not"].get(keys[s + i], []):
                continue
            out[s + i] = pid
    return out


# ---------------------------------------------------------------- edits from the app

def name(data: dict, pid, text: str) -> dict:
    p = data["people"][resolve(data, pid)]
    p["name"] = text.strip() or None
    if not p["name"]:
        p.pop("name")
    return data


def hide(data: dict, pid, hidden: bool) -> dict:
    """Leave someone out of the People list (strangers, guests). Still searchable by name."""
    p = data["people"][resolve(data, pid)]
    if hidden:
        p["hidden"] = True
    else:
        p.pop("hidden", None)
    return data


def merge(data: dict, ids) -> str:
    """Pool groups into the first named one (else the biggest). Returns the id that's left."""
    ids = list(dict.fromkeys(resolve(data, i) for i in ids))
    ids = [i for i in ids if i in data["people"]]
    if len(ids) < 2:
        return ids[0] if ids else None
    keep = next((i for i in ids if data["people"][i].get("name")),
                max(ids, key=lambda i: data["people"][i].get("faces", 0)))
    for i in ids:
        if i == keep:
            continue
        data["merged"][i] = keep
        data["people"][keep]["faces"] = data["people"][keep].get("faces", 0) + data["people"][i].get("faces", 0)
    flatten(data)  # what was merged into them now points at `keep` too
    return keep


def flatten(data: dict) -> dict:
    """Merges one level deep: every merged group points straight at the person it ended up in
    (a merge into someone who was merged later is followed to the end). Same people, same faces;
    it only makes each group stand on its own, to list and to unmerge one by one."""
    data["merged"] = {i: resolve(data, i) for i in data["merged"]}
    data["merged"] = {i: t for i, t in data["merged"].items() if i != t}
    return data


def merged_into(data: dict, pid) -> list:
    """Every group merged into this person, at any depth (as if the merges were one level)."""
    pid = resolve(data, pid)
    return [i for i in data["merged"] if i in data["people"] and i != pid and resolve(data, i) == pid]


def group_ids(data: dict, pid) -> set:
    """This group and every group merged into it, however deep."""
    out, todo = set(), [str(pid)]
    while todo:
        i = todo.pop()
        if i in out:
            continue
        out.add(i)
        todo += [c for c, t in data["merged"].items() if str(t) == i]
    return out


def unmerge(data: dict, ids) -> list:
    """Undo merges: each group gets its own faces back; only that group (merges are one level,
    so what was merged into it earlier stays with the person it's leaving)."""
    flatten(data)
    done = []
    for i in map(str, ids):
        if i not in data["merged"]:
            continue
        target = resolve(data, i)
        del data["merged"][i]
        if target in data["people"]:
            t = data["people"][target]
            t["faces"] = max(0, t.get("faces", 0) - data["people"].get(i, {}).get("faces", 0))
        done.append(i)
    return done


def not_person(data: dict, key: str, pid) -> dict:
    """This face isn't that person (it then joins the next closest group, or none)."""
    pid = resolve(data, pid)
    lst = data["not"].setdefault(key, [])
    if pid not in lst:
        lst.append(pid)
    return data


def split(data: dict, key: str, pid, emb: np.ndarray) -> str:
    """Take one face out of a group into a new group of its own (seeded by that face)."""
    not_person(data, key, pid)
    new = str(data["next"])
    data["next"] += 1
    data["people"][new] = {"centroids": [pack(emb)], "faces": 1, "clips": 1, "created": time.time()}
    return new
