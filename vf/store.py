"""The index lives next to the footage: one hidden SQLite file per folder, `.videofinder.db`.

Everything about that folder's clips is inside (frames, thumbnails, tags, fingerprints), with
file names relative to the folder, so it survives a different mount point or another Mac.
One packed file instead of loose JPGs, so photo apps scanning the share don't import thumbnails.

The NAS copy is the source of truth. SQLite over SMB can't be trusted with locking, so we
never open it there: read it by copying it to a local cache, write it by building locally
and replacing the NAS file in one rename.
"""
import hashlib
import json
import filecmp
import os
import shutil
import socket
import sqlite3
import time
from pathlib import Path

import numpy as np

DB_NAME = ".videofinder.db"
# Your own keywords and favorites. A separate small file so re-indexing (maybe from another
# Mac) never overwrites them, and readable if ever needed: {"clips": {"file.MP4": {...}}}.
USER_NAME = ".videofinder-user.json"
LOCK_NAME = ".videofinder.lock"
SCHEMA_VERSION = 1
LOCK_STALE = 6 * 3600  # a lock older than this is from a crashed run
CACHE = Path(os.environ.get("VF_CACHE_DIR",
                            Path.home() / "Library/Application Support/Video Finder/cache"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS clips (
  id INTEGER PRIMARY KEY, file TEXT UNIQUE NOT NULL, size INTEGER, mtime REAL,
  duration REAL, date TEXT, camera TEXT, lens TEXT, gamma TEXT, info TEXT);
CREATE TABLE IF NOT EXISTS frames (
  clip_id INTEGER NOT NULL, idx INTEGER NOT NULL, t REAL NOT NULL, thumb BLOB,
  labels TEXT, sounds TEXT, PRIMARY KEY (clip_id, idx));
-- Written descriptions of a few frames per clip (one per shot), JSON from the caption model.
CREATE TABLE IF NOT EXISTS captions (
  clip_id INTEGER NOT NULL, idx INTEGER NOT NULL, model TEXT NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY (clip_id, idx));
-- One row per clip and model: float16 matrix, row i = frame idx i.
CREATE TABLE IF NOT EXISTS vectors (
  clip_id INTEGER NOT NULL, kind TEXT NOT NULL, model TEXT NOT NULL, dim INTEGER NOT NULL,
  data BLOB NOT NULL, PRIMARY KEY (clip_id, kind));
"""


def skip_dir(name: str) -> bool:
    """Folders never indexed or searched: hidden ones, and camera proxies (the ZV-E1's Proxy/
    holds small copies of the clips beside it)."""
    return name.startswith(".") or name.lower() == "proxy"


def is_proxy(path) -> bool:
    return any(part.lower() == "proxy" for part in Path(path).parts)


def connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    db.execute("INSERT OR IGNORE INTO meta VALUES ('schema', ?)", (str(SCHEMA_VERSION),))
    return db


def cache_path(folder: Path) -> Path:
    key = hashlib.sha1(str(folder.resolve()).encode()).hexdigest()[:16]
    return CACHE / f"{folder.name[:40]}-{key}.db"


def pull(folder: Path) -> Path | None:
    """Local copy of the folder's index, refreshed if the NAS one changed. None if there's none."""
    remote = folder / DB_NAME
    local = cache_path(folder)
    try:
        st = remote.stat()
    except OSError:
        return local if local.exists() else None  # NAS offline: last known copy
    stamp = local.with_suffix(".stamp")
    sig = f"{st.st_size}:{st.st_mtime}"
    if not local.exists() or not stamp.exists() or stamp.read_text() != sig:
        local.parent.mkdir(parents=True, exist_ok=True)
        tmp = local.with_suffix(".tmp")
        shutil.copyfile(remote, tmp)
        tmp.replace(local)
        stamp.write_text(sig)
        (local.parent / (local.name + ".folder")).write_text(str(folder))
    return local


def pull_all(folders) -> dict:
    """{local copy: folder} for the folders whose index could be pulled, 16 at a time: each pull
    is a round trip to the NAS, and one after the other they take minutes."""
    from concurrent.futures import ThreadPoolExecutor
    folders = [str(f) for f in folders]
    with ThreadPoolExecutor(16) as pool:
        got = list(pool.map(lambda f: pull(Path(f)), folders))
    return {local: f for local, f in zip(got, folders) if local}


def indexed_folders(roots) -> list:
    """Every indexed folder under the roots, as this Mac knows them: the folders it has a local
    copy of (written whenever an index is pulled or pushed here, and the engine's watcher pulls
    what other Macs index). Listing the whole library on the NAS instead took over an hour while
    the NAS was busy. A root this Mac has no copy from at all is still listed."""
    markers = [m.read_text().strip() for m in CACHE.glob("*.db.folder")]
    out = set()
    for root in map(str, roots):
        mine = [f for f in markers if (f == root or f.startswith(root.rstrip("/") + "/"))
                and not is_proxy(f[len(root):])]
        if mine:
            out.update(mine)
        elif os.path.isdir(root):
            from . import naswalk
            for dirpath, dirnames, files in naswalk.walk(root):
                dirnames[:] = [d for d in dirnames if not skip_dir(d)]
                if DB_NAME in files:
                    out.add(dirpath)
    return sorted(out)


CHANGED_NAME = ".videofinder-changed"   # beside the people file; new content = some index changed
_library = {}


def mark_changed(folder: Path):
    """Tell the face grouping (on any Mac) that an index under the library changed. Found by
    walking up to the folder that holds the people file; a few stats, no listing."""
    folder = Path(folder)
    if folder not in _library:
        _library[folder] = next((p for p in (folder, *list(folder.parents)[:4])
                                 if (p / ".videofinder-people.json").exists()), None)
    base = _library[folder]
    if base:
        try:
            (base / CHANGED_NAME).write_text(f"{time.time_ns()} {socket.gethostname()}")
        except OSError:
            pass


def change_token(base: Path) -> str | None:
    try:
        return (Path(base) / CHANGED_NAME).read_text()
    except OSError:
        return None


def push(folder: Path, local: Path):
    """Replace the NAS copy in one step (copy beside it, then rename). Not when nothing changed:
    a rewritten index looks changed to every Mac, which then reads that folder again."""
    nas = folder / DB_NAME
    if not (nas.exists() and nas.stat().st_size == local.stat().st_size and filecmp.cmp(local, nas, shallow=False)):
        tmp = folder / (DB_NAME + ".tmp")
        shutil.copyfile(local, tmp)
        # The NAS refuses the rename ("Resource busy") while another Mac or the search engine has
        # the index open: wait a little, then write over it in place instead.
        for wait in (1, 3, 10, 0):
            try:
                tmp.replace(nas)
                break
            except OSError:
                if wait:
                    time.sleep(wait)
        else:
            shutil.copyfile(local, nas)
            tmp.unlink(missing_ok=True)
        mark_changed(folder)
    st = (folder / DB_NAME).stat()
    local.with_suffix(".stamp").write_text(f"{st.st_size}:{st.st_mtime}")
    (local.parent / (local.name + ".folder")).write_text(str(folder))


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class Lock:
    """Keeps two Macs from indexing the same folder at once."""

    def __init__(self, folder: Path):
        self.path = folder / LOCK_NAME
        self.me = f"{socket.gethostname()}:{os.getpid()}"

    def __enter__(self):
        try:
            owner, when = self.path.read_text().rsplit(" ", 1)
            host, _, pid = owner.rpartition(":")
            # A run on this Mac that was killed can't clean up after itself: take over its lock.
            dead_here = host == socket.gethostname() and pid.isdigit() and not _alive(int(pid))
            if owner != self.me and not dead_here and time.time() - float(when) < LOCK_STALE:
                raise RuntimeError(f"{self.path.parent} is being indexed by {owner}")
        except (OSError, ValueError):
            pass
        self.path.write_text(f"{self.me} {time.time()}")
        return self

    def refresh(self):
        self.path.write_text(f"{self.me} {time.time()}")

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


def put_vectors(db, clip_id, kind, model, vecs: np.ndarray):
    v = vecs.astype(np.float16)
    db.execute("INSERT OR REPLACE INTO vectors VALUES (?,?,?,?,?)",
               (clip_id, kind, model, v.shape[1], v.tobytes()))


def get_vectors(db, kind):
    """{clip_id: (model, float32 matrix)}"""
    out = {}
    for cid, model, dim, data in db.execute(
            "SELECT clip_id, model, dim, data FROM vectors WHERE kind=?", (kind,)):
        out[cid] = (model, np.frombuffer(data, np.float16).reshape(-1, dim).astype(np.float32))
    return out


def clip_row(db, file):
    return db.execute("SELECT id, size, mtime FROM clips WHERE file=?", (file,)).fetchone()


def add_clip(db, file, st, meta, frames, thumbs, labels, sounds):
    """Insert or replace one clip and its frames. Returns the clip id."""
    old = clip_row(db, file)
    if old:
        for t in ("frames", "vectors", "captions"):
            db.execute(f"DELETE FROM {t} WHERE clip_id=?", (old[0],))
        db.execute("DELETE FROM clips WHERE id=?", (old[0],))
    cur = db.execute(
        "INSERT INTO clips (file,size,mtime,duration,date,camera,lens,gamma,info) VALUES (?,?,?,?,?,?,?,?,?)",
        (file, st.st_size, st.st_mtime, meta.get("duration"), meta.get("date"), meta.get("camera"),
         meta.get("lens"), meta.get("gamma"),
         json.dumps({k: meta.get(k) for k in ("width", "height")})))
    cid = cur.lastrowid
    db.executemany("INSERT INTO frames VALUES (?,?,?,?,?,?)",
                   [(cid, i, f["t"], thumbs[i], json.dumps(labels[i]), json.dumps(sounds[i]))
                    for i, f in enumerate(frames)])
    return cid


def read_user(folder: Path) -> dict:
    """Keywords/favorites for a folder; falls back to the cached copy when the NAS is offline."""
    local = cache_path(folder).with_suffix(".user.json")
    for p in (folder / USER_NAME, local):
        try:
            data = json.loads(p.read_text())
            if p != local:
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_text(json.dumps(data))
            return data
        except (OSError, ValueError):
            continue
    return {"clips": {}}


def update_user(folder: Path, file: str, **changes) -> dict:
    """Read-modify-write one clip's entry, replacing the NAS file in one rename."""
    data = read_user(folder)
    entry = {**data["clips"].get(file, {}), **changes}
    entry = {k: v for k, v in entry.items() if v}  # drop empty tags / favorite=False
    if entry:
        data["clips"][file] = entry
    else:
        data["clips"].pop(file, None)
    text = json.dumps(data, indent=1, ensure_ascii=False)
    tmp = folder / (USER_NAME + ".tmp")
    tmp.write_text(text)
    tmp.replace(folder / USER_NAME)
    cache_path(folder).with_suffix(".user.json").write_text(text)
    return entry


def update_photo_user(folder: Path, file: str, **changes) -> dict:
    """As update_user, for a photo: its keywords / favorite / hidden words go under "photos"
    in the same folder file (phone folders hold videos and photos side by side)."""
    data = read_user(folder)
    data.setdefault("clips", {})
    photos = data.setdefault("photos", {})
    entry = {**photos.get(file, {}), **changes}
    entry = {k: v for k, v in entry.items() if v}
    if entry:
        photos[file] = entry
    else:
        photos.pop(file, None)
    if not photos:
        data.pop("photos")
    text = json.dumps(data, indent=1, ensure_ascii=False)
    tmp = folder / (USER_NAME + ".tmp")
    tmp.write_text(text)
    tmp.replace(folder / USER_NAME)
    local = cache_path(folder).with_suffix(".user.json")
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(text)
    return entry


def read_photo_user(folder: Path, nas: bool = True) -> dict:
    """{file: {"tags", "favorite", "not"}} for a photo folder. nas=False: the local copy only
    (no NAS access, for a quick reload)."""
    if nas:
        return read_user(folder).get("photos", {})
    try:
        return json.loads(cache_path(folder).with_suffix(".user.json").read_text()).get("photos", {})
    except (OSError, ValueError):
        return {}
