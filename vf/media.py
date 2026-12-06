"""The Photos timeline: every photo and video in one list, newest first, by month.

The apps ask for the months first (how many items each, for the scrubber and the grid's layout),
then each month's items as it scrolls into view. Photos come from vf.photos, videos from the
library the search uses (Live Photo videos stay out: they play on their photo).
"""
import os
import re
import threading
import json
from datetime import datetime, timedelta

UNDATED = "none"   # the month key of everything without a date, listed last
# Screenshots and screen recordings: a section of their own, left out of All.
SHOT_NAME = re.compile(r"screen ?shot|screenshot|capture d.?[ée]cran|screen ?recording|^rpreplay", re.I)


def is_screenshot_photo(name: str) -> bool:
    """iPhone and Mac screenshots are PNGs (photos never are); others say so in their name."""
    return name.lower().endswith(".png") or bool(SHOT_NAME.search(name))


def is_screen_video(c) -> bool:
    return bool(SHOT_NAME.search(c["name"])) or (c.get("camera") or "").startswith(("Apple Mac", "Mac"))


def wanted(group: str, kind: str) -> bool:
    """kind as the apps ask: all (photos + videos), photo, video, screenshot or hidden (vf.hidden)."""
    return group == kind or (kind == "all" and group not in ("screenshot", "hidden"))


_lock = threading.Lock()
_cache = {}


def wall_time(d: str | None) -> str | None:
    """"YYYY-MM-DDTHH:MM:SS" as the clock read where it was taken. Videos come with an offset
    (-05:00: already local) or in UTC (Z, from some cameras): those turn into this Mac's time."""
    if not d:
        return None
    try:
        t = datetime.fromisoformat(d.replace("Z", "+00:00"))
    except ValueError:
        return d[:19] if re.match(r"\d{4}-\d{2}-\d{2}", d) else None
    if t.tzinfo is not None and t.utcoffset().total_seconds() == 0:
        t = t.astimezone()  # UTC: this Mac's time zone is the best guess
    t = t.replace(tzinfo=None, microsecond=0)
    if not 1900 < t.year or t > datetime.now() + timedelta(days=2):  # a camera clock never set
        return None
    return t.isoformat()


_guessed = {}


def video_when(c, roots):
    """A video's date, or for one without (no metadata, a clock never set) the same guesses as
    for photos: a date in its name, else the file's date when it agrees with its year folder."""
    w = wall_time(c["date"])
    if w:
        return w
    if c["path"] not in _guessed:
        from .photos import when
        try:
            st = os.stat(c["path"])
            _guessed[c["path"]] = when(None, c["name"], st, c["folder"], roots)
        except OSError:
            _guessed[c["path"]] = None
    return _guessed[c["path"]]


def _edited_away(clips):
    """Clip indexes of video originals with an edit beside them (IMG_1234.MOV + IMG_E1234.MOV)."""
    from .photos import edit_of
    names = {(c["folder"], c["name"].lower()) for c in clips}
    out = set()
    for ci, c in enumerate(clips):
        stem, ext = os.path.splitext(c["name"])
        o = edit_of(stem)
        if o and (c["folder"], (o + ext).lower()) in names:
            out.add((c["folder"], (o + ext).lower()))
    return {ci for ci, c in enumerate(clips) if (c["folder"], c["name"].lower()) in out}


def entries(lib, photos):
    """[(when, kind, ref, group)] newest first, undated last. ref = clip index or photo id. Remembered
    until the library or the photos are reloaded."""
    from . import hidden as hiding
    rs = hiding.rules()
    key = (id(lib), id(photos), hiding.stamp())
    with _lock:
        if _cache.get("key") == key:
            return _cache["entries"]
    out = []
    if lib is not None:
        from .photos import ROOTS
        roots = json.loads(ROOTS.read_text()) if ROOTS.exists() else []
        hidden = _edited_away(lib.clips)
        for ci, c in enumerate(lib.clips):
            if c.get("live") or ci in hidden:
                continue
            w = video_when(c, roots)
            group = "hidden" if rs and hiding.is_hidden(c.get("camera"), w, rs) else \
                "screenshot" if is_screen_video(c) else "video"
            out.append((w, "video", ci, group))
    if photos is not None:
        for p in photos.items:
            group = "hidden" if rs and hiding.is_hidden(p.get("camera"), p["date"], rs) else \
                "screenshot" if is_screenshot_photo(p["name"]) else "photo"
            out.append((p["date"], "photo", p["id"], group))
    out.sort(key=lambda e: (e[0] is not None, e[0] or "", str(e[2])), reverse=True)
    with _lock:
        _cache.update(key=key, entries=out, months={})
    return out


def hidden_refs(lib, photos):
    """(clip indexes, photo ids) a hide rule (vf.hidden) keeps out of the grid and search."""
    from . import hidden
    if not hidden.rules():
        return set(), set()
    es = entries(lib, photos)
    return ({r for _, k, r, g in es if g == "hidden" and k == "video"},
            {r for _, k, r, g in es if g == "hidden" and k == "photo"})


def _month(when):
    return when[:7] if when else UNDATED


def months(lib, photos, kind="all"):
    """[{"month": "2026-11", "count": n}, …] newest first; "none" (no date) last."""
    entries(lib, photos)  # brings the cache up to date (a library, photo or hidden-rules change)
    with _lock:
        hit = _cache.get("months", {}).get(kind)
    if hit is not None:
        return hit
    counts = {}
    order = []
    for when, k, _, group in entries(lib, photos):
        if not wanted(group, kind):
            continue
        m = _month(when)
        if m not in counts:
            counts[m] = 0
            order.append(m)
        counts[m] += 1
    res = [{"month": m, "count": counts[m]} for m in order]
    with _lock:
        _cache.setdefault("months", {})[kind] = res
    return res


_SHOOT = re.compile(r"^\d{4}-\d{2}(?:-\d{2})?[ _-]+(.+)$")
_shoot_of_folder = {}


def shoot_name(path: str):
    """A shoot's name from its folder: .../2025-07-01-lake-trip/a6700/C0001.MP4 -> "Lake Trip"
    (the nearest dated folder above the file); None when there's none (phone folders, plain dates).
    The same rule as the Mac app's Shoot.name."""
    folder = os.path.dirname(path or "")
    hit = _shoot_of_folder.get(folder, False)
    if hit is not False:
        return hit
    out = None
    for part in reversed(folder.split("/")):
        m = _SHOOT.match(part)
        if m:
            name = re.sub(r"[-_]", " ", m.group(1)).strip()
            # "2014-12-25" reads as "2014-12" + "25": a name needs a letter, a date alone isn't one.
            if not re.search(r"[^\W\d_]", name):
                continue
            out = " ".join(w[:1].upper() + w[1:] for w in name.split()) or None
            break
    _shoot_of_folder[folder] = out
    return out


def shoots(lib, photos, kind="all"):
    """{month: [[shoot or None, how many], …]}: each month's items, in grid order, as runs of the
    same shoot. Small enough to keep in the app, so the timeline can name the shoot anywhere
    (the date scrubber) without loading every month."""
    entries(lib, photos)
    with _lock:
        hit = _cache.get("shoots", {}).get(kind)
    if hit is not None:
        return hit
    out = {}
    for when, k, ref, group in entries(lib, photos):
        if not wanted(group, kind):
            continue
        path = photos.by_id[ref]["path"] if k == "photo" else lib.clips[ref]["path"]
        name = shoot_name(path)
        runs = out.setdefault(_month(when), [])
        if runs and runs[-1][0] == name:
            runs[-1][1] += 1
        else:
            runs.append([name, 1])
    with _lock:
        _cache.setdefault("shoots", {})[kind] = out
    return out


def matching(lib, photos, test, limit=5000):
    """Every item (photo or video, hidden or not) whose (camera, date) passes `test`, newest first,
    in the shape month_items gives."""
    out = []
    for when, k, ref, group in entries(lib, photos):
        cam = photos.by_id[ref].get("camera") if k == "photo" else lib.clips[ref].get("camera")
        if test(cam, when):
            out.append(_item(lib, photos, when, k, ref))
            if len(out) >= limit:
                break
    return out


def _item(lib, photos, when, k, ref):
    if k == "photo":
        p = photos.by_id[ref]
        return {**{x: p[x] for x in ("id", "kind", "name", "path", "aspect", "thumb", "live")}, "date": when,
                "camera": p.get("camera")}
    c = lib.clips[ref]
    frame = c["frames"][len(c["frames"]) // 3] if c["frames"] else None  # a third in: past the start
    return {**lib.summary(ref, [frame] if frame else []), "kind": "video", "date": c["date"],
            "when": when, "camera": c.get("camera")}


def month_items(lib, photos, month, kind="all"):
    """One month's items, newest first, in the shape the apps show (videos as search results)."""
    out = []
    for when, k, ref, group in entries(lib, photos):
        if not wanted(group, kind) or _month(when) != month:
            continue
        out.append(_item(lib, photos, when, k, ref))
    return out
