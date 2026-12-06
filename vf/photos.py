"""Photos for the Photos timeline: when each was taken and a small preview. Nothing else is
analyzed yet.

Each folder with photos gets its own `.videofinder-photos.db` beside them, kept apart from the
video index (`.videofinder.db`) so the two never wait on each other. Same rules as the video
index (vf/store.py): the NAS copy is the truth, read from a local copy, replaced in one rename.

Which files show (one tile per picture):
- a RAW with a JPEG/HEIC of the same name beside it (DSC0001.ARW + DSC0001.JPG): the JPEG only;
- an edited photo (IMG_E1234.HEIC, or <name>_E.<ext> from the iPhone backup): the edit only;
- a Live Photo: the photo, with its short video (IMG_1234.MOV) remembered for playing on hover.

  python -m vf.photos <library root>...
"""
import base64
import filecmp
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np

from . import naswalk, run, store

DB_NAME = ".videofinder-photos.db"
LOCK_NAME = ".videofinder-photos.lock"
CACHE = store.CACHE.parent / "photo-cache"   # apart from the video index copies (server.py lists those)
TOOL = Path(__file__).resolve().parent.parent / "bin" / "photo-thumbs"
ROOTS = store.CACHE.parent / "roots.json"
PUSH_EVERY = 300
BATCH = 200          # photos per helper run (the helper reads 6 at a time)

RAW = {".arw", ".dng", ".cr2", ".cr3", ".nef", ".raf", ".orf", ".rw2", ".srw", ".pef"}
STILL = {".heic", ".heif", ".jpg", ".jpeg", ".png", ".gif", ".tif", ".tiff", ".webp", ".avif", ".bmp"}
PHOTO = RAW | STILL
LIVE_VIDEO = {".mov", ".mp4"}
NO_DATE = "no-date"   # library folder of photos whose date is unknown: always at the end

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS photos (
  id INTEGER PRIMARY KEY, file TEXT UNIQUE NOT NULL, size INTEGER, mtime REAL,
  date TEXT, w INTEGER, h INTEGER, thumb BLOB, live TEXT, raw TEXT);
"""


# ---- which files show -------------------------------------------------------------------------

def edit_of(stem: str) -> str | None:
    """The original's name for an edited photo: IMG_E1234 -> IMG_1234, PXL_2023…_E -> PXL_2023…"""
    m = re.match(r"^([A-Za-z]+)_E(\d+)$", stem)
    if m:
        return f"{m.group(1)}_{m.group(2)}"
    if stem.endswith("_E") and len(stem) > 2:
        return stem[:-2]
    return None


def pick(names):
    """{shown file: {"live": video name or None, "raw": RAW name or None}} for one folder's files."""
    by_stem = {}
    for n in names:
        stem, ext = os.path.splitext(n)
        by_stem.setdefault(stem.lower(), {})[ext.lower()] = n
    edited_originals = set()
    for n in names:
        stem, ext = os.path.splitext(n)
        if ext.lower() in PHOTO and (o := edit_of(stem)):
            edited_originals.add(o.lower())
    out = {}
    for stem, exts in by_stem.items():
        stills = [exts[e] for e in sorted(exts) if e in STILL]
        raws = [exts[e] for e in sorted(exts) if e in RAW]
        if not stills and not raws:
            continue
        if stem in edited_originals:
            continue  # the edit shows instead
        # HEIC/JPEG first (smaller, what the camera or phone made of it), the RAW kept beside it.
        prefer = sorted(stills, key=lambda n: [".heic", ".jpg", ".jpeg"].index(os.path.splitext(n)[1].lower())
                        if os.path.splitext(n)[1].lower() in (".heic", ".jpg", ".jpeg") else 9)
        shown = prefer[0] if prefer else raws[0]
        live = next((exts[e] for e in sorted(exts) if e in LIVE_VIDEO), None)
        if live is None and (o := edit_of(os.path.splitext(shown)[0])):
            # An edited Live Photo whose edit has no video of its own: the original's.
            live = next((v for e, v in sorted(by_stem.get(o.lower(), {}).items()) if e in LIVE_VIDEO), None)
        out[shown] = {"live": live, "raw": raws[0] if prefer and raws else None}
    return out


# ---- dates ------------------------------------------------------------------------------------

NAME_DATE = [
    re.compile(r"(?<!\d)((?:19|20)\d{2})(\d{2})(\d{2})[_\-T ]?(\d{2})(\d{2})(\d{2})(?!\d)"),   # IMG_20190512_143000
    re.compile(r"(?<!\d)((?:19|20)\d{2})-(\d{2})-(\d{2})[ _T.\-](\d{2})[.\-:](\d{2})[.\-:](\d{2})"),  # 2019-05-12 14.30.00
    re.compile(r"(?<!\d)((?:19|20)\d{2})-(\d{2})-(\d{2})(?!\d)"),                             # 2019-05-12
]


def name_date(name: str) -> str | None:
    for rx in NAME_DATE:
        m = rx.search(name)
        if m:
            g = [int(x) for x in m.groups()] + [0, 0, 0]
            try:
                return datetime(g[0], g[1], g[2], g[3], g[4], g[5]).isoformat()
            except ValueError:
                continue
    return None


def folder_year(folder: Path, roots) -> int | None:
    for r in roots:
        if str(folder) == r or str(folder).startswith(r.rstrip("/") + "/"):
            name = os.path.basename(r.rstrip("/"))
            return int(name) if re.fullmatch(r"(19|20)\d\d", name) else None
    return None


def in_no_date(folder, roots) -> bool:
    return any((str(folder) == r or str(folder).startswith(r.rstrip("/") + "/"))
               and os.path.basename(r.rstrip("/")).lower() == NO_DATE for r in roots)


EARLIEST = "1995"  # before this, a date is a camera clock never set (1904 = the Mac's zero date)


def plausible(d: str) -> bool:
    return EARLIEST <= d <= datetime.now().isoformat()[:4] + "-12-31"


def folder_date(folder) -> str | None:
    """A date from the folders, for files that say nothing themselves: the nearest folder named
    after its day ("2019-05-12-guitar") -> noon that day; a month folder under a year
    ("2024/phone/11") -> the 1st at midnight, so it sits at the end (bottom) of its month."""
    parts = Path(folder).parts
    for part in reversed(parts):
        m = re.match(r"^((?:19|20)\d\d)-(\d\d)-(\d\d)(?!\d)", part)
        if m:
            try:
                return datetime(int(m[1]), int(m[2]), int(m[3]), 12).isoformat()
            except ValueError:
                return None
    for i, part in enumerate(parts):
        if re.fullmatch(r"(19|20)\d\d", part):
            for later in parts[i + 1:]:
                if re.fullmatch(r"0[1-9]|1[0-2]", later):
                    return datetime(int(part), int(later), 1).isoformat()
    return None


def when(exif_date, name, st, folder, roots):
    """When the photo was taken: the camera's date, else one in the file name, else the file's
    date when it agrees with the year folder it's in (a copy's date is when it was copied)."""
    if in_no_date(folder, roots):
        return None
    if exif_date and plausible(exif_date):
        return exif_date
    d = name_date(name)
    if d:
        return d
    d = folder_date(folder)
    if d:
        return d
    y = folder_year(folder, roots)
    m = datetime.fromtimestamp(st.st_mtime)
    if y and m.year == y:
        return m.replace(microsecond=0).isoformat()
    return None


# ---- the folder index -------------------------------------------------------------------------

def cache_path(folder: Path) -> Path:
    return CACHE / store.cache_path(folder).name


def connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    # Added later: the camera ("Sony ZV-E1", "Apple iPhone 15 Pro"; "" = the photo doesn't say).
    if "camera" not in {r[1] for r in db.execute("PRAGMA table_info(photos)")}:
        db.execute("ALTER TABLE photos ADD COLUMN camera TEXT")
    return db


def camera_name(make, model) -> str:
    """EXIF make + model written as the videos' cameras are ("SONY", "ZV-E1" -> "Sony ZV-E1")."""
    make = re.sub(r"\s+(corporation|corp\.?|co\.,?\s*ltd\.?|imaging|company)\b.*$", "", (make or "").strip(), flags=re.I)
    if make.isupper() and len(make) > 3:
        make = make.title()
    model = (model or "").strip()
    if model and make.lower() in model.lower():
        return model
    return f"{make} {model}".strip()


def read_cameras(paths):
    """{file name: camera} from the photos' headers only (bin/photo-thumbs --meta)."""
    p = subprocess.run([str(TOOL), "--meta"], input="\n".join(str(x) for x in paths), capture_output=True, text=True)
    out = {}
    for line in p.stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not d.get("error"):
            out[os.path.basename(d["file"])] = camera_name(d.get("make"), d.get("model"))
    return out


def pull(folder: Path) -> Path | None:
    """Local copy of the folder's photo index, refreshed if the NAS one changed (as store.pull)."""
    remote, local = folder / DB_NAME, cache_path(folder)
    try:
        st = remote.stat()
    except OSError:
        return local if local.exists() else None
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


def push(folder: Path, local: Path):
    """As store.push: replaced in one rename, and only when it changed (then the face grouping
    is told, since photo faces are grouped with the videos')."""
    nas = folder / DB_NAME
    if not (nas.exists() and nas.stat().st_size == local.stat().st_size and filecmp.cmp(local, nas, shallow=False)):
        tmp = folder / (DB_NAME + ".tmp")
        shutil.copyfile(local, tmp)
        tmp.replace(nas)
        store.mark_changed(folder)
    st = nas.stat()
    local.with_suffix(".stamp").write_text(f"{st.st_size}:{st.st_mtime}")
    (local.parent / (local.name + ".folder")).write_text(str(folder))


class Lock(store.Lock):
    def __init__(self, folder: Path):
        super().__init__(folder)
        self.path = folder / LOCK_NAME


def read_batch(paths):
    """{file name: helper result} for these photos (bin/photo-thumbs)."""
    return read_batch_sized(paths, None)


def read_batch_sized(paths, size):
    """read_batch with the picture's short side at `size` (default 320)."""
    p = subprocess.run([str(TOOL)] + (["--size", str(size)] if size else []), input="\n".join(str(x) for x in paths), capture_output=True, text=True)
    out = {}
    for line in p.stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        out[os.path.basename(d["file"])] = d
    return out


def index_folder(folder: Path, names, roots, log=print):
    shown = pick(names)
    with Lock(folder) as lock:
        local = pull(folder) or cache_path(folder)
        local.parent.mkdir(parents=True, exist_ok=True)
        db = connect(local)
        have = {f: (i, s, m) for i, f, s, m in db.execute("SELECT id, file, size, mtime FROM photos")}
        changed = False
        for f, (i, _, _) in list(have.items()):
            if f not in shown:
                db.execute("DELETE FROM photos WHERE id=?", (i,))
                changed = True
        stats, todo = {}, []
        for f in sorted(shown):
            try:
                st = naswalk.stat(folder / f)
            except OSError:
                continue
            stats[f] = st
            row = have.get(f)
            if row and row[1] == st.st_size and abs(row[2] - st.st_mtime) <= 1:
                continue
            todo.append(f)
        # Live / RAW companions can come and go without the photo changing.
        for f, extra in shown.items():
            if f in have and f not in todo:
                cur = db.execute("SELECT live, raw FROM photos WHERE file=?", (f,)).fetchone()
                if cur != (extra["live"], extra["raw"]):
                    db.execute("UPDATE photos SET live=?, raw=? WHERE file=?", (extra["live"], extra["raw"], f))
                    changed = True
        if todo:
            log(f"{folder}: {len(shown)} photos, {len(todo)} to read")
        last_push = time.time()
        try:
            for n in range(0, len(todo), BATCH):
                run.check()
                chunk = todo[n:n + BATCH]
                run.progress(running=True, phase="photos", folder=str(folder), done=n, total=len(todo), clip=chunk[0])
                got = read_batch([folder / f for f in chunk])
                run.check()
                for f in chunk:
                    d, st = got.get(f), stats[f]
                    if not d or d.get("error"):
                        log(f"  {f}: {d.get('error') if d else 'not read'}")
                        continue
                    db.execute("INSERT OR REPLACE INTO photos (file,size,mtime,date,w,h,thumb,live,raw,camera) "
                               "VALUES (?,?,?,?,?,?,?,?,?,?)",
                               (f, st.st_size, st.st_mtime, when(d.get("date"), f, st, folder, roots),
                                d.get("w"), d.get("h"), base64.b64decode(d["thumb"]),
                                shown[f]["live"], shown[f]["raw"], camera_name(d.get("make"), d.get("model"))))
                    changed = True
                db.commit()
                if time.time() - last_push > PUSH_EVERY:
                    push(folder, local)
                    lock.refresh()
                    last_push = time.time()
            # Photos read before cameras were kept: their camera from the header (fast, no picture).
            missing = [f for (f,) in db.execute("SELECT file FROM photos WHERE camera IS NULL")]
            for n in range(0, len(missing), 500):
                run.check()
                chunk = missing[n:n + 500]
                run.progress(running=True, phase="photos", folder=str(folder), done=n, total=len(missing), clip=chunk[0])
                cams = read_cameras([folder / f for f in chunk])
                db.executemany("UPDATE photos SET camera=? WHERE file=?", [(cams.get(f, ""), f) for f in chunk])
                db.commit()
                changed = True
        finally:
            db.commit()
            db.close()
            if changed or not (folder / DB_NAME).exists():
                push(folder, local)


def photo_folders(roots):
    """(folder, [file names]) for every folder with photos under the roots."""
    for root in roots:
        if not os.path.isdir(root):
            print(f"Not found (NAS not connected?): {root}", flush=True)
            continue
        for dirpath, dirnames, files in naswalk.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not store.skip_dir(d))
            if any(os.path.splitext(f)[1].lower() in PHOTO for f in files):
                yield Path(dirpath), [f for f in files if not f.startswith(".")]


def main(args):
    roots = [str(Path(a).resolve()) for a in args] or (json.loads(ROOTS.read_text()) if ROOTS.exists() else [])
    if not TOOL.exists():
        print(f"ERROR: {TOOL} is missing: run setup.sh", flush=True)
        sys.exit(1)
    run.install()
    all_roots = json.loads(ROOTS.read_text()) if ROOTS.exists() else roots
    try:
        for folder, names in photo_folders(roots):
            run.check()
            try:
                index_folder(folder, names, all_roots)
            except RuntimeError as e:  # another Mac is on it
                print(f"skip: {e}", flush=True)
    except run.Stopped:
        print("paused: the next run continues from here", flush=True)
        run.finished(phase="photos", paused=True)
        return
    run.finished(phase="photos", paused=False)


# ---- the engine side: the photos as the server lists them -------------------------------------

class Photos:
    """Every indexed photo, from the local copies of the folder photo indexes."""

    def __init__(self, pull_first=True, walk=None):
        """pull_first: refresh the local copies from the NAS. walk (default: pull_first): also list
        the NAS for folders indexed since (slow on a busy NAS; the watcher skips it)."""
        walk = pull_first if walk is None else walk
        roots = json.loads(ROOTS.read_text()) if ROOTS.exists() else []
        self.sources = {}   # local copy -> folder
        CACHE.mkdir(parents=True, exist_ok=True)
        markers = {m: m.read_text() for m in CACHE.glob("*.db.folder")}
        known = {f for f in markers.values()}
        folders = set()
        for root in roots:
            mine = [f for f in known if f == root or f.startswith(root.rstrip("/") + "/")]
            folders |= set(mine)
            if walk and os.path.isdir(root):
                for dirpath, dirnames, files in naswalk.walk(root):
                    dirnames[:] = [d for d in dirnames if not store.skip_dir(d)]
                    if DB_NAME in files:
                        folders.add(dirpath)
        from concurrent.futures import ThreadPoolExecutor
        flist = sorted(folders)
        with ThreadPoolExecutor(16) as pool:
            got = list(pool.map(lambda f: pull(Path(f)) if pull_first else
                                (cache_path(Path(f)) if cache_path(Path(f)).exists() else None), flist))
        self.sources = {local: f for local, f in zip(got, flist) if local}
        self.dbs = {local.stem: local for local in self.sources}
        self.items = []
        # What vf.photolook saw: search vectors (float16, a zero row = not looked at yet), faces
        # (rows: item index, face n, box, good, stem, photo row id) and descriptions.
        vec_rows, vecs, self.face_rows, face_embs, self.captions = [], [], [], [], {}
        for local, folder in self.sources.items():
            try:
                db = sqlite3.connect(f"file:{local}?mode=ro", uri=True)
                cols = {r[1] for r in db.execute("PRAGMA table_info(photos)")}
                rows = db.execute("SELECT id, file, date, w, h, live, " + ("camera" if "camera" in cols else "NULL")
                                  + " FROM photos").fetchall()
                tables = {t for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                pv = db.execute("SELECT clip_id, data FROM vectors WHERE kind='picture'").fetchall() \
                    if "vectors" in tables else []
                pf = db.execute("SELECT clip_id, n, x, y, w, h, quality, emb FROM faces").fetchall() \
                    if "faces" in tables else []
                pc = db.execute("SELECT photo_id, data FROM captions WHERE data IS NOT NULL").fetchall() \
                    if "captions" in tables else []
                db.close()
            except sqlite3.Error:
                continue
            at = {}
            for i, f, d, w, h, live, cam in rows:
                at[i] = len(self.items) + len(at)
            for i, data in pv:
                if i in at and len(data) == 1152 * 2:
                    vec_rows.append(at[i])
                    vecs.append(data)
            for i, n, x, y, w, h, q, emb in pf:
                if i in at:
                    self.face_rows.append((at[i], n, (x, y, w, h), q == "good", local.stem, i))
                    face_embs.append(emb)
            for i, data in pc:
                if i in at:
                    try:
                        self.captions[at[i]] = json.loads(data)
                    except ValueError:
                        pass
            for i, f, d, w, h, live, cam in rows:
                if not d:  # no date: the folder's day or month, if it has one (no NAS access)
                    d = folder_date(folder) if not in_no_date(folder, roots) else None
                elif not plausible(d):  # an impossible date, read before that check existed
                    try:
                        d = when(None, f, os.stat(Path(folder) / f), folder, roots)
                    except OSError:
                        d = None
                self.items.append({"id": f"p:{local.stem}:{i}", "kind": "photo", "name": f,
                                   "path": str(Path(folder) / f), "date": d, "folder": folder,
                                   "aspect": round(w / h, 3) if w and h else 1.0,
                                   "thumb": f"/pthumb/{local.stem}/{i}",
                                   "live": str(Path(folder) / live) if live else None, "camera": cam or None})
        # Your keywords, favorites and hidden words (vf.store: "photos" in the folder's user file).
        with ThreadPoolExecutor(16) as pool:
            users = dict(zip(self.sources.values(), pool.map(
                lambda f: store.read_photo_user(Path(f), nas=pull_first), self.sources.values())))
        for p in self.items:
            u = users.get(p["folder"], {}).get(p["name"])
            p["tags"], p["favorite"], p["not"] = (u.get("tags", []), bool(u.get("favorite")), u.get("not", [])) \
                if u else ([], False, [])
        self.by_id = {p["id"]: p for p in self.items}
        self.vectors = np.zeros((len(self.items), 1152), np.float16)
        if vecs:
            self.vectors[vec_rows] = np.frombuffer(b"".join(vecs), np.float16).reshape(-1, 1152)
        self.looked = np.zeros(len(self.items), bool)
        self.looked[vec_rows] = True
        self.face_emb = (np.frombuffer(b"".join(face_embs), np.float16).reshape(-1, 512)
                         if face_embs else np.zeros((0, 512), np.float16))
        self.people_stamp = None  # who each face is: facelib.apply_photo_people

    def changed(self, quick=False) -> bool:
        """A folder photo index on the NAS is newer than the copy loaded, or one was indexed on
        this Mac since (vf.photos leaves a marker beside its local copy). quick: nothing was saved
        on the NAS since the last look, so only the local markers are checked."""
        known = {str(local) for local in self.sources}
        if any(str(m.with_suffix("")) not in known for m in CACHE.glob("*.db.folder")):
            return True
        if quick:
            return False
        from concurrent.futures import ThreadPoolExecutor

        def differs(item):
            local, folder = item
            try:
                st = (Path(folder) / DB_NAME).stat()
            except OSError:
                return False
            stamp = local.with_suffix(".stamp")
            return not stamp.exists() or stamp.read_text() != f"{st.st_size}:{st.st_mtime}"
        with ThreadPoolExecutor(16) as pool:
            return any(pool.map(differs, list(self.sources.items())))


if __name__ == "__main__":
    main(sys.argv[1:])
