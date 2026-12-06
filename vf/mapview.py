"""The Map page: every photo and video that has a place, and what's inside a zone.

points(): one small row per spot ([lat, lon, kind, sure, count]), so the whole library loads in
one go and the app groups it into bubbles as you zoom. items(): the photos and videos in a box,
newest first, in the shape the Photos grid shows. Both take the same filters: kind, days,
"sure only" (the file's own GPS or placed by hand, no "maybe"), how many days a "maybe" may be
from the GPS footage it comes from, and a place by name ("Gaspésie", as "in Gaspésie" in a search).
"""
import bisect
import threading
import time
from pathlib import Path

from . import media, places

_lock = threading.Lock()
_base = {"key": None, "rows": []}
_cache = {}  # filters -> [row]
DAY = 86400.0


def _path(lib, photos, k, ref):
    if k == "video":
        c = lib.clips[ref]
        return c["path"], c.get("camera"), c.get("date")
    p = photos.by_id[ref]
    return str(Path(p["folder"]) / p["name"]), p.get("camera"), p.get("date")


def _ts(when):
    t = places._when(when) if when else None
    return t.timestamp() if t else None


def _rows(lib, photos):
    """Every photo and video with where it was (or may have been):
    [when, kind, ref, group, path, camera, date, lat, lon, sure, gap days, from path, app's guess].
    Without a place of its own or a guess from the app, the GPS footage nearest in time (most often
    the iPhone's) gives one, with how many days apart it was: the Maybe filter decides how far is fine."""
    es = media.entries(lib, photos)
    pl = places._load()
    key = (id(es), len(es), pl["stamp"])
    with _lock:
        if _base["key"] == key:
            return _base["rows"]
    root = pl["root"] or ""
    rows, when_of = [], {}
    for when, k, ref, group in es:
        try:
            path, camera, date = _path(lib, photos, k, ref)
        except (KeyError, IndexError):
            continue
        when_of[path] = when
        g = places.at(path, camera, date)
        if g is None:
            rows.append([when, k, ref, group, path, camera, date, None, None, False, None, None, False])
        else:
            rows.append([when, k, ref, group, path, camera, date, g["lat"], g["lon"], not g.get("maybe"),
                         0.0, g.get("fromPath"), bool(g.get("maybe"))])
    # The app's guesses: how far in time from the file they come from.
    sure = sorted((t, r) for r in rows if r[9] and (t := _ts(r[0])) is not None)
    times = [t for t, _ in sure]
    for r in rows:
        if r[12]:
            t, ts = _ts(r[0]), _ts(when_of.get(r[11]))
            r[10] = abs(t - ts) / DAY if t is not None and ts is not None else 0.0
        elif r[7] is None and times:
            t = _ts(r[0])
            if t is None:
                continue
            i = bisect.bisect_left(times, t)
            best = min((j for j in (i - 1, i) if 0 <= j < len(times)), key=lambda j: abs(times[j] - t))
            src = sure[best][1]
            rel = r[4][len(root):] if root and r[4].startswith(root) else r[4]
            if places.refused(rel, r[5], r[6], pl["no"]):
                continue
            r[7], r[8], r[10], r[11] = src[7], src[8], abs(times[best] - t) / DAY, src[4]
    with _lock:
        _base.update(key=key, rows=rows)
        _cache.clear()
    return rows


def _placed(lib, photos, kind, day_from, day_to, sure_only, place, maybe_days=None):
    """The rows that pass the filters. maybe_days None: the app's own guesses only; a number:
    any "maybe" (the app's or the nearest GPS footage in time) at most that many days apart."""
    rows = _rows(lib, photos)
    key = (id(rows), kind, day_from, day_to, sure_only, (place or "").strip().lower(), maybe_days)
    with _lock:
        if key in _cache:
            return _cache[key]
    near = None
    if place and place.strip():
        near, _, _ = places.near_filter("in " + place.strip())
        if near is None:
            near, _, _ = places.near_filter("near " + place.strip())
        if near is None:
            return []  # a place we can't find: nothing, rather than everything
    out = []
    for r in rows:
        when, k, ref, group, path, camera, date, lat, lon, sure, gap, src, app = r
        if lat is None or not media.wanted(group, kind):
            continue
        if not sure:
            if sure_only:
                continue
            if maybe_days is None and not app:
                continue
            if maybe_days is not None and gap > maybe_days:
                continue
        day = (when or "")[:10]
        if day_from and (not day or day < day_from):
            continue
        if day_to and (not day or day > day_to):
            continue
        if near is not None and not near(path, camera, date, point={"lat": lat, "lon": lon}):
            continue
        out.append(r)
    with _lock:
        if len(_cache) > 12:
            _cache.clear()
        _cache[key] = out
    return out


def points(lib, photos, kind="all", day_from=None, day_to=None, sure_only=False, place=None, maybe_days=None):
    """{"points": [[lat, lon, video 0/1, sure 0/1, count]], "total", "days": [first, last]}:
    spots rounded to ~10 m, so a shoot's hundred photos are one row."""
    t0 = time.time()
    rows = _placed(lib, photos, kind, day_from, day_to, sure_only, place, maybe_days)
    spots = {}
    days = [d for d in ((r[0] or "")[:10] for r in rows) if d]
    for r in rows:
        k, lat, lon, sure = r[1], r[7], r[8], r[9]
        key = (round(lat, 4), round(lon, 4), 1 if k == "video" else 0, 1 if sure else 0)
        spots[key] = spots.get(key, 0) + 1
    return {"points": [[*k, n] for k, n in spots.items()], "total": len(rows),
            "days": [min(days), max(days)] if days else None, "ms": int((time.time() - t0) * 1000)}


def items(lib, photos, south, west, north, east, kind="all", day_from=None, day_to=None,
          sure_only=False, place=None, maybe_days=None, limit=3000):
    """The photos and videos in that box, newest first (as the Photos grid shows them), each with
    "sure": False for a "maybe" place."""
    rows = _placed(lib, photos, kind, day_from, day_to, sure_only, place, maybe_days)
    across = west > east  # a box over the date line
    out, total = [], 0
    for r in rows:
        when, k, ref, lat, lon, sure, gap, src = r[0], r[1], r[2], r[7], r[8], r[9], r[10], r[11]
        if not (south <= lat <= north):
            continue
        if not ((lon >= west or lon <= east) if across else (west <= lon <= east)):
            continue
        total += 1
        if len(out) < limit:
            try:
                out.append({**media._item(lib, photos, when, k, ref), "sure": sure, "lat": lat, "lon": lon,
                            **({} if sure else {"gapDays": round(gap or 0, 2),
                                                "from": Path(src).name if src else None})})
            except (KeyError, IndexError, TypeError):
                pass
    return {"items": out, "total": total}
