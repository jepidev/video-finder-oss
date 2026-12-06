"""The Bin: videos you deleted from Video Finder wait here 30 days before they're really deleted.

A deleted video is moved (instantly: same disk) into `.videofinder-bin/` beside the library folders
on the NAS, e.g. Photos/.videofinder-bin/2026-11-02/<id>-IMG_1234.MOV, and listed in that folder's
bin.json with where it came from. Restoring moves it back. The engine empties what's older than
30 days (purge, at start and every few hours). The bin's folder starts with a dot, so it's never
indexed; the folder the video left drops it from its index (now, or on the next analysis if
another Mac is indexing that folder).
"""
import json
import os
import shutil
import socket
import sqlite3
import time
import uuid
from pathlib import Path

from . import store

KEEP_DAYS = 30
BIN_NAME = ".videofinder-bin"
ROOTS = store.CACHE.parent / "roots.json"


def _roots():
    try:
        return [Path(r) for r in json.loads(ROOTS.read_text())]
    except (OSError, ValueError):
        return []


def bin_for(path: Path) -> Path:
    """The bin on the same disk as this file: beside the library folder that holds it."""
    for root in _roots():
        if path == root or root in path.parents:
            base = root.parent
            try:
                if os.stat(base).st_dev == os.stat(path).st_dev:
                    return base / BIN_NAME
            except OSError:
                pass
            return root / BIN_NAME
    return path.parent / BIN_NAME


def bins():
    """Every bin folder there is (one per disk, usually one)."""
    seen = []
    for root in _roots():
        for b in (root.parent / BIN_NAME, root / BIN_NAME):
            if b not in seen and (b / "bin.json").exists():
                seen.append(b)
    return seen


def _read(b: Path) -> list:
    try:
        return json.loads((b / "bin.json").read_text())
    except (OSError, ValueError):
        return []


def _write(b: Path, items: list):
    tmp = b / f"bin.json.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(items, indent=1))
    os.replace(tmp, b / "bin.json")


def items():
    """What's in the bin, newest first, with the days left before each is really deleted."""
    out = []
    for b in bins():
        for it in _read(b):
            left = KEEP_DAYS - (time.time() - it["binned"]) / 86400
            out.append({**it, "bin": str(b), "daysLeft": max(0, int(left + 0.999))})
    return sorted(out, key=lambda i: -i["binned"])


def binned_paths() -> set:
    return {it["original"] for b in bins() for it in _read(b)}


def move_to_bin(path: str) -> dict:
    """Move one video into the bin. Raises OSError when it can't (NAS gone, file missing)."""
    moved, failed = move_many([path], forget=False)
    if failed:
        raise failed[0][1]
    forget_in_index(Path(path))
    return moved[0]


def move_many(paths, forget=True, why=None):
    """Move videos into the bin, writing each bin's list once. Returns (moved items, [(path,
    error)]). forget: drop them from their folders' indexes afterwards, in the background.
    why: {path: reason} for the deleted log ("duplicate of 2025/…/IMG_1.mov")."""
    moved, failed, per_bin = [], [], {}
    day = time.strftime("%Y-%m-%d")
    for path in paths:
        src = Path(path)
        try:
            if not src.is_file():
                raise FileNotFoundError(path)
            b = bin_for(src)
            (b / day).mkdir(parents=True, exist_ok=True)
            iid = uuid.uuid4().hex[:12]
            dest = b / day / f"{iid}-{src.name}"
            size = src.stat().st_size
            fp = _fingerprint(src, size)
            os.rename(src, dest)  # same disk: a rename, nothing copied
        except OSError as e:
            failed.append((path, e))
            continue
        item = {"id": iid, "original": str(src), "stored": str(dest.relative_to(b)), "size": size,
                "fingerprint": fp, "binned": time.time(), "by": socket.gethostname(),
                "why": (why or {}).get(path)}
        per_bin.setdefault(b, []).append(item)
        moved.append(item)
    for b, items in per_bin.items():
        _write(b, _read(b) + items)
        # The deleted log is never emptied: the backup check (vf.backup) reads it to tell a
        # file you deleted on purpose from one that went missing.
        with open(b / "deleted.jsonl", "a") as f:
            for it in items:
                f.write(json.dumps({k: it[k] for k in ("original", "size", "fingerprint", "binned", "by", "why")}) + "\n")
    if forget and moved:
        import threading
        threading.Thread(target=forget_many, args=([Path(i["original"]) for i in moved],), daemon=True).start()
    return moved, failed


def _fingerprint(path, size):
    from .backup import fingerprint
    try:
        return fingerprint(path, size)
    except OSError:
        return None


def forget_many(paths):
    by_folder = {}
    for p in paths:
        by_folder.setdefault(p.parent, []).append(p)
    for ps in by_folder.values():
        forget_in_index(*ps)


def restore_many(ids) -> list:
    return [restore(i) for i in ids]


def restore(iid: str) -> dict:
    for b in bins():
        its = _read(b)
        it = next((i for i in its if i["id"] == iid), None)
        if it is None:
            continue
        dest = Path(it["original"])
        if dest.exists():
            raise FileExistsError(str(dest))
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(b / it["stored"], dest)
        _write(b, [i for i in its if i["id"] != iid])
        with open(b / "deleted.jsonl", "a") as f:
            f.write(json.dumps({"original": it["original"], "restored": time.time()}) + "\n")
        return it  # the folder's next analysis indexes it again
    raise KeyError(iid)


def purge(log=print):
    """Really delete what has waited KEEP_DAYS days."""
    cutoff = time.time() - KEEP_DAYS * 86400
    for b in bins():
        its = _read(b)
        old = [i for i in its if i["binned"] < cutoff]
        if not old:
            continue
        for i in old:
            try:
                (b / i["stored"]).unlink(missing_ok=True)
            except OSError as e:
                log(f"Bin: couldn't delete {i['stored']}: {e}")
                its = [x for x in its if x is not i] + [i]  # try again next time
                continue
        gone = {i["id"] for i in old if not (b / i["stored"]).exists()}
        _write(b, [i for i in its if i["id"] not in gone])
        for day in b.iterdir():
            if day.is_dir():
                try:
                    day.rmdir()  # only when empty
                except OSError:
                    pass
        if gone:
            log(f"Bin: deleted {len(gone)} video(s) after {KEEP_DAYS} days")


def forget_in_index(*srcs: Path):
    """Drop the moved video from its folder's index, as the next analysis would. Skipped while
    another Mac is indexing that folder (that run drops it)."""
    folder = srcs[0].parent  # all in one folder
    try:
        with store.Lock(folder):
            local = store.pull(folder)
            if not local:
                return
            db = store.connect(local)
            gone = 0
            for src in srcs:
                row = db.execute("SELECT id FROM clips WHERE file=?", (src.name,)).fetchone()
                if not row:
                    continue
                for t in ("frames", "vectors", "captions", "faces", "face_frames", "transcripts"):
                    try:
                        db.execute(f"DELETE FROM {t} WHERE clip_id=?", (row[0],))
                    except sqlite3.OperationalError:  # no such table in this index
                        pass
                db.execute("DELETE FROM clips WHERE id=?", (row[0],))
                gone += 1
            db.commit()
            db.close()
            if gone:
                store.push(folder, local)
    except (RuntimeError, OSError):
        pass
