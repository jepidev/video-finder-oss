"""Hidden: photos and videos from one camera over some days, kept out of the Photos grid and search
(say, someone else's phone over a few days). Nothing is moved or deleted.

The rules live in one small JSON file next to the people file at the library root on the NAS
(`.videofinder-hidden.json`), so every Mac and the iPhone agree:

  {"version": 1, "next": 3, "rules": [{"id": "1", "camera": "Apple iPhone 12", "from": "2024-01-10",
                                       "to": "2024-01-12", "created": 1793650000.0}]}
"""
import json
import os
import threading
import time
from pathlib import Path

from . import nas, people, store

FILE_NAME = ".videofinder-hidden.json"
_lock = threading.Lock()
_cache = {}


def path() -> Path | None:
    roots_file = store.CACHE.parent / "roots.json"
    roots = json.loads(roots_file.read_text()) if roots_file.exists() else []
    try:
        return people.library_root(roots) / FILE_NAME
    except ValueError:
        return None


def stamp():
    """Never waits long on the NAS (nas.cached): a slow NAS keeps the rules known last."""
    p = path()
    return nas.cached(("stat", str(p)), lambda: nas.signature(p))


def load() -> dict:
    p = path()
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError, AttributeError):
        data = {}
    return {"version": 1, "next": 1, "rules": [], **data}


def _save(data):
    p = path()
    if p is None:
        raise OSError("no library folder")
    tmp = p.with_name(p.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({**data, "updated": time.time()}, indent=1, ensure_ascii=False))
    tmp.replace(p)


def add(camera: str, start: str, end: str) -> dict:
    """Hide `camera` from day `start` to day `end` (YYYY-MM-DD, both included)."""
    start, end = sorted([start[:10], end[:10]])
    with _lock:
        data = load()
        rule = {"id": str(data["next"]), "camera": camera, "from": start, "to": end, "created": time.time()}
        data["next"] += 1
        data["rules"].append(rule)
        _save(data)
        nas.forget(("stat", str(path())))  # our own change shows at once
        _cache.update(stamp=None, rules=data["rules"])
    return rule


def remove(rule_id: str):
    with _lock:
        data = load()
        data["rules"] = [r for r in data["rules"] if r["id"] != str(rule_id)]
        _save(data)
        nas.forget(("stat", str(path())))  # our own change shows at once
        _cache.update(stamp=None, rules=data["rules"])


def rules() -> list:
    """The rules, read again only when the file changed."""
    s = stamp()
    with _lock:
        known = "rules" in _cache
    if _cache.get("stamp") != s or not known:
        data = nas.cached(("hidden", s), load, max_age=3600, wait=1.0 if known else 30)
        if data is not None:
            with _lock:
                _cache.update(stamp=s, rules=data["rules"])
    with _lock:
        return _cache.get("rules", [])


def is_hidden(camera: str | None, day: str | None, rs=None) -> bool:
    """day: "YYYY-MM-DD..." (only the date counts)."""
    if not camera or not day:
        return False
    d = day[:10]
    return any(r["camera"] == camera and r["from"] <= d <= r["to"] for r in (rules() if rs is None else rs))
