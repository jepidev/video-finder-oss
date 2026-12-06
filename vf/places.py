"""Where footage was shot: the GPS the files carry, and a "maybe" for the rest.

1. read: exiftool reads the GPS of every clip and photo the index knows (iPhone videos keep it
   in a location tag, photos in EXIF; DJI videos from 2023 on carry none). Only new files after
   the first run. Kept in .videofinder-places.json beside the people file, so every Mac sees it.
2. guess: a clip or photo with no GPS gets a "maybe" when footage with GPS was shot in the same
   folder or on the same day and all of it is in one spot (within SPREAD). On a day spent in
   several places, the GPS footage nearest in time is used, within a few hours only: camera
   clocks are often off, so time alone never decides closer than that.
3. "Not here" in the apps (someone else's photos, another trip): "no" rules for one file, a
   folder, or a camera on a day; a guess they match isn't shown.

Usage: python -m vf.places [folders...]   (the analysis' step; the folders are ignored)
"""
import bisect
import shutil
import json
import math
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from . import photos as photolib
from . import store

FILE_NAME = ".videofinder-places.json"
SPREAD_KM = 3.0      # footage this close together counts as one spot
NEAR_HOURS = 3.0     # a day in several places: the GPS footage within this much time (clocks drift)
# Homebrew's folder isn't on the PATH of an app opened from the Finder or of ssh.
EXIFTOOL = shutil.which("exiftool") or next(
    (p for p in ("/opt/homebrew/bin/exiftool", "/usr/local/bin/exiftool") if os.path.exists(p)), "exiftool")
# Between two days with GPS ("one place on the 15th and the 17th"): the days in the gap get a guess
# when both ends are this close, at most this many days apart.
BETWEEN_KM = 60.0
BETWEEN_DAYS = 4
PARALLEL = 6         # exiftool processes reading the NAS at once


def library_root() -> Path | None:
    from . import facelib
    p = facelib.people_path()
    return p.parent if p else None


def path() -> Path | None:
    r = library_root()
    return r / FILE_NAME if r else None


def km(a, b) -> float:
    (la1, lo1), (la2, lo2) = a, b
    p1, p2 = math.radians(la1), math.radians(la2)
    dp, dl = p2 - p1, math.radians(lo2 - lo1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(min(1, h)))


# ---- what the index knows ---------------------------------------------------------------------

def known_items(root: Path):
    """{relative path: date or ""} for every clip and photo of the index (local copies, no NAS walk)."""
    out = {}
    for cache in (store.CACHE, photolib.CACHE):
        table = "clips" if cache == store.CACHE else "photos"
        for db in cache.glob("*.db"):
            try:
                folder = Path(Path(str(db) + ".folder").read_text().strip())
                c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                rows = c.execute(f"SELECT file, date FROM {table}").fetchall()
                c.close()
            except (OSError, sqlite3.Error):
                continue
            for f, d in rows:
                try:
                    rel = str((folder / f).relative_to(root))
                except ValueError:
                    continue
                out[rel] = d or ""
    return out


# ---- reading GPS ------------------------------------------------------------------------------

def read_gps(root: Path, rels: list) -> dict:
    """{rel: [lat, lon]} for those files that have GPS (exiftool, several at once)."""
    out = {}
    chunks = [rels[i:i + 400] for i in range(0, len(rels), 400)]

    def run(chunk):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("\n".join(str(root / r) for r in chunk))
            args = f.name
        try:
            r = subprocess.run([EXIFTOOL, "-n", "-fast", "-j", "-q", "-q", "-GPSLatitude", "-GPSLongitude",
                                "-@", args], capture_output=True, text=True, timeout=1800)
            rows = json.loads(r.stdout or "[]")
        except (subprocess.SubprocessError, ValueError):
            rows = []
        finally:
            os.unlink(args)
        got = {}
        for row in rows:
            la, lo = row.get("GPSLatitude"), row.get("GPSLongitude")
            if isinstance(la, (int, float)) and isinstance(lo, (int, float)) and (la or lo):
                try:
                    got[str(Path(row["SourceFile"]).relative_to(root))] = [round(la, 6), round(lo, 6)]
                except ValueError:
                    pass
        return got

    t0, done = time.time(), 0
    with ThreadPoolExecutor(PARALLEL) as ex:
        for got, chunk in zip(ex.map(run, chunks), chunks):
            out.update(got)
            done += len(chunk)
            print(f"  {done}/{len(rels)} files read, {len(out)} with GPS, {time.time() - t0:.0f}s", flush=True)
    return out


# ---- guessing ---------------------------------------------------------------------------------

def _when(d: str):
    try:
        return datetime.fromisoformat(d[:19])
    except ValueError:
        return None


def _centre(points):
    """The spot most of them are at (the point with most others within SPREAD), and whether all are.
    Points are grouped on a ~1 km grid first, so a folder of 3,000 photos costs a few cells, not 9 million pairs."""
    cells = defaultdict(list)
    for q in points:
        cells[(round(q[0], 2), round(q[1], 2))].append(q)
    keys = list(cells)
    best = max(keys, key=lambda c: sum(len(cells[o]) for o in keys if km(c, o) <= SPREAD_KM))
    near = [q for o in keys if km(best, o) <= SPREAD_KM for q in cells[o]]
    lat = sorted(q[0] for q in near)[len(near) // 2]
    lon = sorted(q[1] for q in near)[len(near) // 2]
    return [lat, lon], len(near) == len(points), len(near) / len(points)


def guess(items: dict, gps: dict) -> dict:
    """{rel: [lat, lon, from rel, how]} for footage without GPS ("folder", "day" or "time"); "between"
    adds [radius km, the other end's rel]: no GPS that day, the same place the days around it."""
    by_folder, by_day = defaultdict(list), defaultdict(list)
    for rel, d in items.items():
        if rel in gps:
            by_folder[str(Path(rel).parent)].append(rel)
            if d:
                by_day[d[:10]].append(rel)
    # A shoot's subfolders (videos/, drone/, photos/…) are one place: "2026/2026-08-01-lake trip".
    def shoot(rel):
        return "/".join(Path(rel).parts[:2])
    by_shoot = defaultdict(list)
    for folder, rels in by_folder.items():
        by_shoot[shoot(folder + "/x")].extend(rels)
    # Each pool's centre and its footage sorted by time, worked out once.
    centres, timelines = {}, {}

    def centre(key, pool):
        if key not in centres:
            spot, single, share = _centre([gps[r] for r in pool])
            src = min(pool, key=lambda r: km(gps[r], spot))
            centres[key] = (spot, single, src, share)
        return centres[key]

    def timeline(key, pool):
        if key not in timelines:
            timelines[key] = sorted((w, r) for r in pool if (w := _when(items[r])))
        return timelines[key]

    out = {}
    for rel, d in items.items():
        if rel in gps:
            continue
        folder = str(Path(rel).parent)
        for how, key, pool in (("folder", ("f", folder), by_folder.get(folder, [])),
                               ("folder", ("s", shoot(rel)), by_shoot.get(shoot(rel), [])),
                               ("day", ("d", d[:10] if d else ""), by_day.get(d[:10], []) if d else [])):
            if not pool:
                continue
            spot, single, src, share = centre(key, pool)
            # One spot; or no date to tell the spots apart (drone clips often have none) and most
            # of the shoot was at one of them.
            if single or (not d and how == "folder" and share >= 0.6):
                out[rel] = [spot[0], spot[1], src, how]
                break
            # Several places that day: the GPS footage nearest in time, if close enough.
            t = _when(d) if d else None
            line = timeline(key, pool) if t else []
            if line:
                i = bisect.bisect_left(line, (t, ""))
                gap, src = min((abs((line[j][0] - t).total_seconds()) / 3600, line[j][1])
                               for j in (i - 1, i) if 0 <= j < len(line))
                if gap <= NEAR_HOURS:
                    out[rel] = [gps[src][0], gps[src][1], src, "time"]
                    break

    # Days with no GPS at all: where you were the days around them, when both ends are near each
    # other (a few days in one place). Far apart (on the road): no guess.
    ends = {}  # day -> (first GPS footage of the day, last), by time
    for day, pool in by_day.items():
        line = sorted((w, r) for r in pool if (w := _when(items[r])))
        if line:
            ends[day] = (line[0][1], line[-1][1])
    days = sorted(ends)
    for rel, d in items.items():
        if rel in gps or rel in out or not d or d[:10] in ends:
            continue
        i = bisect.bisect_left(days, d[:10])
        if i == 0 or i == len(days):
            continue
        before, after = days[i - 1], days[i]
        try:
            span = (datetime.fromisoformat(after) - datetime.fromisoformat(before)).days
        except ValueError:
            continue
        if span > BETWEEN_DAYS:
            continue
        a, b = ends[before][1], ends[after][0]
        apart = km(gps[a], gps[b])
        if apart <= BETWEEN_KM:
            lat, lon = (gps[a][0] + gps[b][0]) / 2, (gps[a][1] + gps[b][1]) / 2
            out[rel] = [lat, lon, a, "between", round(max(5.0, apart / 2 + 5), 1), b]
    return out


# ---- synced shoots: the phone's route at the true moment ------------------------------------------
#
# A synced shoot (vf/sync) has every clip's start on one shared clock, so a clip without GPS
# (Osmo, Insta360, Sony) was where the phone was at that moment: between the phone's GPS footage
# just before and just after it. Much better than the camera clocks, which can be hours off
# (on one ride, the guesses from the clocks were many km off, half the time).

ROUTE_EDGE_MIN = 10.0  # before the phone's first GPS clip / after its last: only this close


def route_guesses(root, gps: dict, placed: dict) -> tuple[dict, set]:
    """({rel: [lat, lon, from rel, "synced", radius km, other rel]}, every clip of a synced shoot):
    the guesses for clips without GPS in synced shoots; the second set lets the caller drop the
    clock-based guesses there that this can't replace."""
    from . import sync
    out, covered = {}, set()
    try:
        shoots = sync.history([str(root)])
    except Exception as e:  # noqa: BLE001 - no sync files readable: nothing to add
        print(f"places: synced shoots not read ({e})", flush=True)
        return out, covered
    for h in shoots:
        shoot = Path(h["shoot"])
        try:
            base = str(shoot.relative_to(root))
        except ValueError:
            continue
        clips = sync.read(shoot).get("clips", {})
        when = {f"{base}/{r}": v["start"] for r, v in clips.items() if v.get("start")}
        covered |= set(when)
        known = {**gps, **placed}
        anchors = sorted((t, r) for r, t in when.items() if r in known)
        if not anchors:
            continue
        ts = [t for t, _ in anchors]
        for rel, t in when.items():
            if rel in known:
                continue
            i = bisect.bisect_left(ts, t)
            if 0 < i < len(ts):
                (ta, ra), (tb, rb) = anchors[i - 1], anchors[i]
                pa, pb = known[ra], known[rb]
                f = (t - ta) / (tb - ta) if tb > ta else 0.0
                lat, lon = pa[0] + (pb[0] - pa[0]) * f, pa[1] + (pb[1] - pa[1]) * f
                # How sure: the farther the two fixes (a detour off the straight line between
                # them), the bigger the circle; at least 300 m.
                radius = max(0.3, min(km(pa, pb) * 0.35, 25.0))
                near, other = (ra, rb) if f <= 0.5 else (rb, ra)
                out[rel] = [round(lat, 6), round(lon, 6), near, "synced", round(radius, 2), other]
            else:
                # Before the phone's first GPS clip or after its last: only a few minutes off.
                t0, r0 = anchors[0] if i == 0 else anchors[-1]
                minutes = abs(t - t0) / 60
                if minutes <= ROUTE_EDGE_MIN:
                    p0 = known[r0]
                    out[rel] = [p0[0], p0[1], r0, "synced", round(max(0.5, minutes * 0.3), 2), r0]
    return out, covered


# ---- for the engine: one clip's or photo's place -----------------------------------------------

_CACHE = {"stamp": None, "gps": {}, "maybe": {}, "no": [], "set": {}, "looked": 0.0, "root": None}


def _load():
    """The places file, read again when it changes; looked at (on the NAS) at most every 5 s,
    since a search asks for every clip and photo."""
    now = time.monotonic()
    if _CACHE["stamp"] is not None and now - _CACHE["looked"] < 5:
        return _CACHE
    _CACHE["looked"] = now
    target = path()
    try:
        st = os.stat(target)
    except (OSError, TypeError):
        return _CACHE
    stamp = (st.st_mtime, st.st_size)
    if _CACHE["stamp"] != stamp:
        data = load_file(target)
        _CACHE.update(stamp=stamp, gps=data.get("gps", {}), maybe=data.get("maybe", {}), no=data.get("no", []),
                      set=data.get("set", {}))
    root = library_root()
    _CACHE["root"] = str(root).rstrip("/") + "/" if root else None
    return _CACHE


def refused(rel: str, camera: str | None, day: str | None, rules) -> bool:
    """A "not here" said for this file, its folder, or its camera on that day."""
    folder = str(Path(rel).parent)
    for r in rules:
        if r.get("file") == rel or r.get("folder") == folder:
            return True
        if r.get("camera") and r.get("camera") == (camera or "") and r.get("day") == (day or "")[:10]:
            return True
    return False


def say_no(file_path: str, scope: str, camera: str | None, day: str | None) -> bool:
    """"Not here" on a guess: scope "file", "folder" or "camera" (that camera on that day)."""
    root, target = library_root(), path()
    try:
        rel = str(Path(file_path).relative_to(root))
    except (TypeError, ValueError):
        return False
    rule = {"file": rel} if scope == "file" else {"folder": str(Path(rel).parent)} if scope == "folder" \
        else {"camera": camera or "", "day": (day or "")[:10]}
    data = load_file(target)
    if rule not in data.setdefault("no", []):
        data["no"].append(rule)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(target)
    _CACHE["stamp"] = None
    return True


def at(file_path: str, camera: str | None = None, day: str | None = None) -> dict | None:
    """{"lat", "lon"} from the file's own GPS, or with "maybe": True, "from" (the file it was
    taken from) and "how" ("folder", "day", "time") when it's a guess. None when unknown."""
    c = _load()
    root = c["root"]
    if not root or not file_path or not file_path.startswith(root):
        return None
    rel = file_path[len(root):]
    if rel in c["set"]:  # placed by hand on the map
        lat, lon = c["set"][rel]
        return {"lat": lat, "lon": lon, "mine": True}
    if rel in c["gps"]:
        lat, lon = c["gps"][rel]
        return {"lat": lat, "lon": lon}
    if rel in c["maybe"] and not refused(rel, camera, day, c["no"]):
        m = c["maybe"][rel]
        lat, lon, src, how = m[:4]
        g = {"lat": lat, "lon": lon, "maybe": True, "from": Path(src).name, "fromPath": root + src, "how": how}
        if len(m) >= 6:  # "between" / "synced": how wide the guess is, and the other end's footage
            g["radius"] = m[4] * 1000
            g["from2"] = Path(m[5]).name
        return g
    return None


def set_place(file_path: str, lat: float | None, lon: float | None) -> bool:
    """You put it on the map ("set"); None clears it. The next vf.places run guesses from it too."""
    root, target = _load()["root"], path()
    if not root or not file_path.startswith(root) or target is None:
        return False
    rel = file_path[len(root):]
    data = load_file(target)
    placed = data.setdefault("set", {})
    if lat is None or lon is None:
        placed.pop(rel, None)
    else:
        placed[rel] = [round(float(lat), 6), round(float(lon), 6)]
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(target)
    _CACHE["stamp"] = None
    return True


# ---- search: "near Quebec City", "within 200 km of Lyon" -----------------------------------------

import re  # noqa: E402

GEOCODE = Path(__file__).resolve().parent.parent / "bin" / "geocode"
# The words before a place. "in" too ("Florence in France"), but then only a name the geocoder
# knows as such: it answers anything ("in the kitchen" -> some shop).
NEAR_RE = re.compile(r"(?<![\w:])(?:within\s+(\d+(?:\.\d+)?)\s*km\s+(?:of|from|around)|(\d+(?:\.\d+)?)\s*km\s+(?:around|from|of)"
                     r"|à\s+(\d+(?:\.\d+)?)\s*km\s+de|near|around|close\s+to|près\s+de|pres\s+de|proche\s+de|autour\s+de"
                     r"|in|at|en|au|aux|à)\s+(?=\S)", re.I)
NOT_A_PLACE = re.compile(r"^(?:the|a|an|my|our|his|her|their|front|slow|la|le|les|l'|un|une|mon|ma|mes|du|des)\b", re.I)


def _named(asked: str, g: dict) -> bool:
    """The geocoder found what was asked ("paris" -> "Paris, Île-de-France, France"), not some
    business that happens to match ("the kitchen" -> a shop's town)."""
    from .facelib import _fold
    # "ile de la madeleine" = "Îles de la Madeleine": plurals don't count.
    sing = lambda n: " ".join(t[:-1] if len(t) > 3 and t.endswith("s") else t for t in n.split())
    a = sing(re.sub(r"[^a-z0-9]+", " ", _fold(asked).lower()).strip())
    parts = [sing(re.sub(r"[^a-z0-9]+", " ", _fold(x).lower()).strip()) for x in (g.get("name") or "").split(",")]
    return bool(a) and any(x and (x == a or x.startswith(a + " ") or a.startswith(x + " ") or a == x.replace(" city", "")
                                     or a.replace(" city", "") == x)
                           for x in parts)


MIN_KM = 30.0
_GEO = {}


def geocode(name: str) -> dict | None:
    """{"lat", "lon", "radius" (m), "name"} from Apple's geocoder; remembered."""
    key = name.strip().lower()
    if key in _GEO:
        return _GEO[key]
    cache = store.CACHE.parent / "geocode.json"
    try:
        known = json.loads(cache.read_text())
    except (OSError, ValueError):
        known = {}
    if key not in known or (known[key] and "kind" not in known[key]):  # older answers lack "kind"
        try:
            r = subprocess.run([str(GEOCODE), name], capture_output=True, text=True, timeout=20)
            known[key] = json.loads(r.stdout) if r.stdout.strip() else None
        except (subprocess.SubprocessError, ValueError, OSError):
            return None
        try:
            cache.write_text(json.dumps(known))
        except OSError:
            pass
    _GEO[key] = known[key]
    return known[key]


_AREAS = {"stamp": None, "cells": {}}


# Places too small for the town list (it has towns of 1,000+): without them a point on the
# Îles-de-la-Madeleine is "nearest" to Souris, PEI.
EXTRA_TOWNS = [
    (47.3836, -61.8592, "Cap-aux-Meules", "CA", "Quebec", "Gaspesie-Iles-de-la-Madeleine"),
    (47.2417, -61.8350, "Havre-Aubert", "CA", "Quebec", "Gaspesie-Iles-de-la-Madeleine"),
    (47.6167, -61.5167, "Grosse-Ile", "CA", "Quebec", "Gaspesie-Iles-de-la-Madeleine"),
    (47.4333, -61.8167, "Fatima", "CA", "Quebec", "Gaspesie-Iles-de-la-Madeleine"),
    (47.5500, -61.7000, "Grande-Entree", "CA", "Quebec", "Gaspesie-Iles-de-la-Madeleine"),
    (48.9333, -64.4833, "Murdochville", "CA", "Quebec", "Gaspesie-Iles-de-la-Madeleine"),
    (49.0500, -64.3500, "Forillon", "CA", "Quebec", "Gaspesie-Iles-de-la-Madeleine"),
    (48.9500, -65.9500, "Parc de la Gaspesie", "CA", "Quebec", "Gaspesie-Iles-de-la-Madeleine"),
]
# Quebec towns the list leaves without a region (nearest-neighbour would put Quebec City in
# Chaudière-Appalaches, across the river).
QC_REGIONS = {
    **{n: "Montreal" for n in ("Baie-D'Urfe", "Beaconsfield", "Cote-Saint-Luc", "Dollard-Des Ormeaux", "Dorval",
                               "Hampstead", "Kirkland", "Montreal-Est", "Montreal-Ouest", "Mont-Royal",
                               "Sainte-Anne-de-Bellevue", "Saint-Laurent", "Saint-Raymond", "Westmount")},
    "Quebec": "Capitale-Nationale", "L'Ancienne-Lorette": "Capitale-Nationale",
    "Bois-des-Filion": "Laurentides", "Cap-Chat": "Gaspesie-Iles-de-la-Madeleine",
    "Les Cedres": "Monteregie", "Saint-Bruno-de-Montarville": "Monteregie", "Vercheres": "Monteregie",
    "Pont Rouge": "Saguenay/Lac-Saint-Jean", "Sainte-Catherine": "Mauricie",
}
_TOWNS = {}


def _towns():
    """The offline town list (reverse_geocoder's, towns of 1,000+) with EXTRA_TOWNS, as a tree for
    "nearest town". A town missing its region (Cap-Chat) takes its nearest neighbour's."""
    if _TOWNS:
        return _TOWNS
    import csv
    import numpy as np
    import reverse_geocoder
    from scipy.spatial import cKDTree
    rows = []
    with open(Path(reverse_geocoder.__file__).parent / "rg_cities1000.csv", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            a2 = r["admin2"] or (QC_REGIONS.get(r["name"], "") if r["cc"] == "CA" and r["admin1"] == "Quebec" else "")
            rows.append([float(r["lat"]), float(r["lon"]), r["name"], r["cc"], r["admin1"], a2])
    rows += [list(t) for t in EXTRA_TOWNS]

    def xyz(lat, lon):
        la, lo = np.radians(lat), np.radians(lon)
        return np.stack([np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)], -1)
    groups = defaultdict(list)
    for i, r in enumerate(rows):
        groups[(r[3], r[4])].append(i)
    for idx in groups.values():
        have = [i for i in idx if rows[i][5]]
        missing = [i for i in idx if not rows[i][5]]
        if have and missing:
            t = cKDTree(xyz(np.array([rows[i][0] for i in have]), np.array([rows[i][1] for i in have])))
            _, near = t.query(xyz(np.array([rows[i][0] for i in missing]), np.array([rows[i][1] for i in missing])))
            for i, j in zip(missing, np.atleast_1d(near)):
                rows[i][5] = rows[have[j]][5]
    lat = np.array([r[0] for r in rows]); lon = np.array([r[1] for r in rows])
    _TOWNS.update(rows=rows, tree=cKDTree(xyz(lat, lon)), xyz=xyz)
    return _TOWNS


def _nearest_towns(points):
    import numpy as np
    t = _towns()
    pts = np.array(points, dtype=float).reshape(-1, 2)
    _, idx = t["tree"].query(t["xyz"](pts[:, 0], pts[:, 1]))
    return [t["rows"][i] for i in np.atleast_1d(idx)]


def _area(point):
    """(country code, province / state / region, county / département / Québec region) of a GPS
    point, from the offline town list; every known point is worked out at once the first time."""
    c = _load()
    if _AREAS["stamp"] != c["stamp"]:
        cells = {(round(la, 2), round(lo, 2)) for la, lo in list(c["gps"].values()) + list(c["set"].values())}
        cells |= {(round(v[0], 2), round(v[1], 2)) for v in c["maybe"].values()}
        cells = sorted(cells)
        found = _nearest_towns(cells) if cells else []
        _AREAS.update(stamp=c["stamp"], cells={k: (f[3], f[4], f[5]) for k, f in zip(cells, found)})
    key = (round(point[0], 2), round(point[1], 2))
    got = _AREAS["cells"].get(key)
    if got is None:
        f = _nearest_towns([key])[0]
        got = _AREAS["cells"][key] = (f[3], f[4], f[5])
    return got


def _region_of(point, kind):
    """("FR",) for a country, ("CA", "Quebec") for a province: None for a city (a circle then)."""
    if kind not in ("country", "region"):
        return None
    try:
        got = _area(point)
    except ImportError:
        return None  # no town list: a circle
    return got[:1] if kind == "country" else got[:2]


def _sing(n: str) -> str:
    """"iles de la madeleine" -> "ile de la madeleine": plurals don't count in names."""
    return " ".join(t[:-1] if len(t) > 3 and t.endswith("s") else t for t in n.split())


def _norm(name: str) -> str:
    from .facelib import _fold
    n = _fold(name).lower()
    n = re.sub(r"^(?:departement|department|region|province|state)\s+(?:de\s+la\s+|de\s+l'|du\s+|des\s+|de\s+|d'|of\s+)?", "", n)
    return re.sub(r"[^a-z0-9]+", " ", n).strip()


_NAMED = {}

# Names said in French (or by locals) for regions the town list knows in English, or not at all.
# A list: those regions; a tuple: a circle (lat, lon, km) for a region with no official border.
REGION_NAMES = {
    "bretagne": ["Brittany"], "normandie": ["Haute-Normandie", "Lower Normandy"],
    "normandy": ["Haute-Normandie", "Lower Normandy"], "corse": ["Corsica"],
    "cote d azur": ["Provence-Alpes-Cote d'Azur"], "toscane": ["Tuscany"], "sicile": ["Sicily"],
    "sardaigne": ["Sardinia"], "lombardie": ["Lombardy"], "pouilles": ["Apulia"], "piemont": ["Piedmont"],
    "baviere": ["Bavaria"], "catalogne": ["Catalonia"], "andalousie": ["Andalusia"], "galice": ["Galicia"],
    "pays basque": ["Basque Country"], "baleares": ["Balearic Islands"], "canaries": ["Canary Islands"],
    "flandre": ["Flanders"], "wallonie": ["Wallonia"], "geneve": ["Geneva"],
    "californie": ["California"], "floride": ["Florida"], "caroline du nord": ["North Carolina"],
    "caroline du sud": ["South Carolina"], "nouveau brunswick": ["New Brunswick"],
    "nouvelle ecosse": ["Nova Scotia"], "colombie britannique": ["British Columbia"],
    "cantons de l est": ["Estrie"], "eastern townships": ["Estrie"],
    "charlevoix": (47.6, -70.25, 60), "iles de la madeleine": (47.4, -61.85, 45),
    "magdalen islands": (47.4, -61.85, 45), "lac saint jean": (48.55, -72.0, 70),
}


def _named_region(asked: str):
    """"gaspesie" -> ("CA", "Quebec", "Gaspesie-Iles-de-la-Madeleine"); "bretagne", "quebec",
    "laurentides", "provence"... : a region by name from the offline town list (Apple's geocoder
    finds a shop called that instead). The words must start a region's name, or be all of it."""
    a = _norm(asked)
    if len(a) < 4:
        return None
    if not _NAMED:
        try:
            import csv
            import reverse_geocoder
            f = Path(reverse_geocoder.__file__).parent / "rg_cities1000.csv"
            counts = defaultdict(int)
            with open(f, encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    counts[(r["cc"], r["admin1"], "")] += 1
                    if r["admin2"]:
                        counts[(r["cc"], r["admin1"], r["admin2"])] += 1
        except (ImportError, OSError):
            _NAMED["none"] = None
            return None
        for key, n in counts.items():
            name = _norm(key[2] or key[1])
            if name and n > _NAMED.get(name, (None, 0))[1]:  # "Georgia": the one with most towns
                _NAMED[name] = (key, n)
    a = {_sing(k): k for k in REGION_NAMES}.get(_sing(a), a)
    if a in REGION_NAMES:
        v = REGION_NAMES[a]
        if isinstance(v, tuple):
            return v  # a circle
        keys = [_NAMED[_norm(n)][0] for n in v if _NAMED.get(_norm(n))]
        return keys or None
    if a in _NAMED and _NAMED[a]:
        return _NAMED[a][0]
    best = None
    for name, v in _NAMED.items():
        if v and (_sing(name).startswith(_sing(a) + " ") or name.startswith(a + "/")) and (best is None or v[1] > best[1]):
            best = v
    return best[0] if best else None


# ---- outlines: "in Gaspésie" by the place's real border (OpenStreetMap) ---------------------------
#
# The first search for a name asks OpenStreetMap's Nominatim for places called that, with their
# outlines (one request; at most one a second, as its rules ask). The answers are kept beside the
# places file on the NAS, so every Mac and later searches need no internet. Of the outlines whose
# name matches, the one holding most of your footage wins (Charlevoix, QC over Charlevoix, MI);
# none holding any: not a place ("cat in garden").

OUTLINES_FILE = ".videofinder-outlines.json"
NOMINATIM = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "VideoFinder/1.0 (personal photo and video library search)"
_OUT = {"stamp": None, "data": None, "last": 0.0, "points": None, "inside": {}}
_OUT_LOCK = __import__("threading").Lock()
_FETCHING = __import__("threading").Lock()


def _outlines_path():
    r = library_root()
    return r / OUTLINES_FILE if r else None


def _outlines() -> dict:
    p = _outlines_path()
    try:
        st = os.stat(p)
        stamp = (st.st_mtime, st.st_size)
    except (OSError, TypeError):
        return _OUT["data"] or {}
    if _OUT["stamp"] != stamp:
        _OUT.update(stamp=stamp, data=load_file(p))
    return _OUT["data"] or {}


def _footage_points():
    """Every distinct place footage is at (GPS, guesses, set by hand), as numpy arrays, with
    the key at() answers are looked up by."""
    import numpy as np
    c = _load()
    if _OUT["points"] is None or _OUT["points"][0] != c["stamp"]:
        keys = {(round(la, 4), round(lo, 4)) for la, lo in list(c["gps"].values()) + list(c["set"].values())}
        keys |= {(round(v[0], 4), round(v[1], 4)) for v in c["maybe"].values()}
        keys = sorted(keys)
        arr = np.array(keys, dtype=float).reshape(-1, 2)
        _OUT.update(points=(c["stamp"], keys, arr[:, 0], arr[:, 1]), inside={})
    return _OUT["points"][1:]


SHORE_KM = 1.5  # just outside the outline counts too: a drone over the water, the beach


def _inside(geo: dict, lat, lon):
    """Which points are inside a GeoJSON Polygon / MultiPolygon (holes too: even-odd rule), or
    within SHORE_KM of its edge."""
    import numpy as np
    polys = [geo["coordinates"]] if geo["type"] == "Polygon" else geo["coordinates"]
    hit = np.zeros(len(lat), dtype=bool)
    pad = SHORE_KM / 111.0
    for rings in polys:
        outer = np.asarray(rings[0], dtype=float)
        x0, y0 = outer[:, 0].min(), outer[:, 1].min()
        x1, y1 = outer[:, 0].max(), outer[:, 1].max()
        xpad = pad / max(np.cos(np.radians((y0 + y1) / 2)), 0.2)
        sel = np.nonzero((lon >= x0 - xpad) & (lon <= x1 + xpad) & (lat >= y0 - pad) & (lat <= y1 + pad))[0]
        if not len(sel):
            continue
        px, py = lon[sel], lat[sel]
        odd = np.zeros(len(sel), dtype=bool)
        for ring in rings:
            r = np.asarray(ring, dtype=float)
            xa, ya, xb, yb = r[:-1, 0], r[:-1, 1], r[1:, 0], r[1:, 1]
            for k in range(0, len(xa), 2000):  # edges in chunks: memory stays small
                ax, ay, bx, by = xa[k:k + 2000], ya[k:k + 2000], xb[k:k + 2000], yb[k:k + 2000]
                crosses = ((ay[None, :] > py[:, None]) != (by[None, :] > py[:, None]))
                with np.errstate(divide="ignore", invalid="ignore"):
                    xi = ax[None, :] + (py[:, None] - ay[None, :]) * (bx - ax)[None, :] / (by - ay)[None, :]
                odd ^= (np.count_nonzero(crosses & (px[:, None] < xi), axis=1) % 2).astype(bool)
        # Outside but by the edge: the distance to the outer ring's nearest segment (in km, flat
        # enough at this scale).
        out_i = np.nonzero(~odd)[0]
        if len(out_i):
            k = np.cos(np.radians(py[out_i]))[:, None] * 111.0
            qx, qy = px[out_i][:, None], py[out_i][:, None]
            r = outer
            near = np.zeros(len(out_i), dtype=bool)
            for j in range(0, len(r) - 1, 2000):
                ax, ay = r[j:j + 2000, 0][None, :], r[j:j + 2000, 1][None, :]
                bx, by = r[j + 1:j + 2001, 0][None, :], r[j + 1:j + 2001, 1][None, :]
                n = min(ax.shape[1], bx.shape[1])
                ax, ay, bx, by = ax[:, :n], ay[:, :n], bx[:, :n], by[:, :n]
                dx, dy = (bx - ax) * k, (by - ay) * 111.0
                wx, wy = (qx - ax) * k, (qy - ay) * 111.0
                t = np.clip((wx * dx + wy * dy) / np.maximum(dx * dx + dy * dy, 1e-12), 0, 1)
                d2 = (wx - t * dx) ** 2 + (wy - t * dy) ** 2
                near |= (d2 <= SHORE_KM ** 2).any(axis=1)
            odd[out_i] |= near
        hit[sel] |= odd
    return hit


def _countries():
    """The countries your footage is in ("us,fr"): where OpenStreetMap looks first."""
    try:
        keys, lat, lon = _footage_points()
        if not keys:
            return ""
        return ",".join(sorted({t[3].lower() for t in _nearest_towns(list(zip(lat, lon)))}))
    except Exception:  # noqa: BLE001 - the town list missing: anywhere
        return ""


def _fetch_outlines(where: str):
    """Places called `where` with an outline, from Nominatim: [{"name", "kind", "geojson"}], or
    None when it couldn't be asked (offline): then nothing is kept, to ask again next time."""
    import urllib.parse
    import urllib.request
    q = {"q": where, "format": "jsonv2", "limit": 8, "polygon_geojson": 1, "polygon_threshold": 0.001}
    cc = _countries()
    out = []
    for params in ([dict(q, countrycodes=cc)] if cc else []) + [q]:
        with _OUT_LOCK:
            wait = 1.1 - (time.time() - _OUT["last"])
            if wait > 0:
                time.sleep(wait)
            _OUT["last"] = time.time()
            try:
                req = urllib.request.Request(NOMINATIM + "?" + urllib.parse.urlencode(params),
                                             headers={"User-Agent": USER_AGENT})
                found = json.load(urllib.request.urlopen(req, timeout=15))
            except (OSError, ValueError):
                return None
        for f in found:
            g = f.get("geojson") or {}
            if g.get("type") in ("Polygon", "MultiPolygon"):  # the name is checked when used
                out.append({"name": f.get("name"), "kind": f"{f.get('category')}/{f.get('type')}", "geojson": g})
        if out:
            break
    return out


def outline(where: str):
    """(name, set of footage place keys inside it) for "in <where>", or None: no such place with an
    outline holding any of your footage, or offline before it was ever fetched."""
    key = _norm(where)
    known = _outlines()
    if key not in known:
        # Search runs as you type: ask OpenStreetMap only once the name has stayed the same a
        # moment ("i", "iles de la mad"... are never sent; its rules forbid autocomplete use).
        _OUT["latest"] = key
        time.sleep(0.9)
        if _OUT.get("latest") != key:
            return None  # typed over: this search is already stale
        with _FETCHING:
            known = _outlines()
            if key in known:  # the clip and photo searches ask together: one request
                return outline(where)
            got = _fetch_outlines(where)
        if got is None:
            return None
        p = _outlines_path()
        if p is not None:
            data = load_file(p)
            data[key] = got
            try:
                tmp = p.with_suffix(".tmp")
                tmp.write_text(json.dumps(data))
                tmp.replace(p)
            except OSError:
                pass
            _OUT["stamp"] = None
        _OUT["data"] = {**(_OUT["data"] or {}), key: got}
        known = _OUT["data"]
    cands = known.get(key) or []
    if not cands:
        return None
    keys, lat, lon = _footage_points()
    best = None
    for i, cnd in enumerate(cands):
        if not _named(where, {"name": cnd.get("name") or ""}):
            continue
        ck = (key, i)
        if ck not in _OUT["inside"]:
            mask = _inside(cnd["geojson"], lat, lon)
            _OUT["inside"][ck] = {keys[j] for j in mask.nonzero()[0]}
        inside = _OUT["inside"][ck]
        if inside and (best is None or len(inside) > len(best[1])):
            best = (cnd["name"], inside)
    return best


def _any_near(g: dict) -> bool:
    """Some footage within the place's circle (or, for a country / province, in it): else a word
    that happens to be a place somewhere ("garden" -> Garden Grove, CA) stays a word."""
    pts, lat, lon = _footage_points()
    region = _region_of((g["lat"], g["lon"]), g.get("kind"))
    if region:
        return any(_region_of(p, g.get("kind")) == region for p in {(round(a, 2), round(b, 2)) for a, b in pts})
    radius = max(MIN_KM, g.get("radius", 0) / 1000 * 1.2)
    return any(km((g["lat"], g["lon"]), p) <= radius for p in pts)


def near_filter(text: str):
    """"drone near Quebec City" -> (test(path, camera, date) -> bool, "drone", label) or (None, text, "")."""
    # The last place word first: "kids in the pool in Paris" -> "Paris".
    for m in reversed(list(NEAR_RE.finditer(text))):
        km_given = next((float(x) for x in m.groups() if x), None)
        where = re.sub(r"[\s,.]+$", "", text[m.end():])
        if not where or NOT_A_PLACE.match(where) or re.match(r"^\d", where):
            continue
        word = m.group(0).strip().lower()
        if not km_given and word in ("in", "at", "en", "au", "aux", "à"):
            # "in Gaspésie": its real border, when OpenStreetMap knows it and your footage is there.
            found = outline(where)
            if found:
                name, inside = found

                def test(file_path, camera=None, day=None, point=None, _in=inside):
                    p = point or at(file_path, camera, day)
                    return p is not None and (round(p["lat"], 4), round(p["lon"], 4)) in _in
                return test, text[:m.start()].strip(), f"in {name}"
        named = None if km_given else _named_region(where)
        if isinstance(named, tuple) and len(named) == 3 and isinstance(named[0], float):
            lat, lon, radius = named  # a region without a border (Charlevoix): a circle
            centre = (lat, lon)

            def test(file_path, camera=None, day=None, point=None):
                p = point or at(file_path, camera, day)
                return p is not None and km(centre, (p["lat"], p["lon"])) <= radius
            return test, text[:m.start()].strip(), f"in {where.title()}"
        if named:
            # A region by name: every point that falls in it (several: Normandy's two halves).
            keys = named if isinstance(named, list) else [named]
            pts, plat, plon = _footage_points()
            if not any(any(a[0] == k[0] and a[1] == k[1] and (not k[2] or a[2] == k[2]) for k in keys)
                       for a in {_area(p) for p in pts}):
                named = None  # none of your footage there ("cat in garden"): just words
        if named:

            def test(file_path, camera=None, day=None, point=None, _keys=keys):
                p = point or at(file_path, camera, day)
                if p is None:
                    return False
                got = _area((p["lat"], p["lon"]))
                return any(got[0] == k[0] and got[1] == k[1] and (not k[2] or got[2] == k[2]) for k in _keys)
            return test, text[:m.start()].strip(), "in " + ", ".join((k[2] or k[1]).replace("-", " ") for k in keys)
        g = geocode(where)
        if g and (km_given or (_named(where, g) and _any_near(g))):
            break
    else:
        return None, text, ""
    centre = (g["lat"], g["lon"])
    region = None if km_given else _region_of(centre, g.get("kind"))
    if region:
        # "near France", "in Quebec": the country (or province) each GPS point falls in.
        def test(file_path, camera=None, day=None, point=None):
            p = point or at(file_path, camera, day)
            return p is not None and _region_of((p["lat"], p["lon"]), g.get("kind")) == region
        rest = text[:m.start()].strip()
        return test, rest, f"in {g.get('name') or where}"
    radius = km_given if km_given else max(MIN_KM, g.get("radius", 0) / 1000 * 1.2)

    def test(file_path, camera=None, day=None, point=None):
        p = point or at(file_path, camera, day)
        return p is not None and km(centre, (p["lat"], p["lon"])) <= radius
    rest = text[:m.start()].strip()
    return test, rest, f"within {radius:.0f} km of {g.get('name') or where}"


# ---- the file ---------------------------------------------------------------------------------

def load_file(target: Path) -> dict:
    try:
        return json.loads(target.read_text())
    except (OSError, ValueError):
        return {}


def main(argv):
    root, target = library_root(), path()
    if root is None:
        print("places: no library root (roots.json)")
        return
    data = load_file(target)
    gps, checked = data.get("gps", {}), set(data.get("checked", []))
    items = known_items(root)
    todo = sorted(r for r in items if r not in checked)
    print(f"places: {len(items)} clips and photos, {len(todo)} not read yet", flush=True)
    if todo:
        gps.update(read_gps(root, todo))
        checked |= set(todo)
        _write(target, gps, data.get("maybe", {}), checked)  # the slow part is kept even if what follows stops
    placed = load_file(target).get("set", {})  # put on the map by hand: as good as GPS for guessing
    maybe = guess(items, {**gps, **{r: p for r, p in placed.items() if r in items}})
    maybe = {r: m for r, m in maybe.items() if r not in placed}
    # Synced shoots: the phone's route at the true moment replaces the guesses from camera clocks
    # (which can be hours off); a clip it can't place keeps only a guess that ignores time.
    route, synced = route_guesses(root, gps, placed)
    for r in synced:
        if r in maybe and maybe[r][3] in ("time", "day", "between") and r not in route:
            del maybe[r]
    maybe.update(route)
    print(f"places: {len(route)} placed along the route of synced shoots", flush=True)
    print(f"places: {sum(r in gps for r in items)} with GPS, {len(maybe)} maybe, "
          f"{len(items) - len(maybe) - sum(r in gps for r in items)} unknown", flush=True)
    _write(target, gps, maybe, checked)


def _write(target, gps, maybe, checked):
    tmp = target.with_suffix(".tmp")
    now = load_file(target)  # "not here" and places set in the apps while this ran
    tmp.write_text(json.dumps({"version": 1, "gps": gps, "maybe": maybe, "checked": sorted(checked),
                               "no": now.get("no", []), "set": now.get("set", {})}))
    tmp.replace(target)


if __name__ == "__main__":
    main(sys.argv[1:])
