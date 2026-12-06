"""Compare the backup NAS with the library: is every file on the backup also here?

  python -m vf.backup <backup Photos folder> <library Photos folder>

Every file counts (photos too), hidden files and the NAS's own clutter aside. A backup file is
"here" when the same relative path has the same size, or failing that the same name and size
sits anywhere here (moved), or a file with the same size and the same fingerprint (renamed).
Anything else is missing here. The reverse list (here, not on the backup) is what the next
backup should copy. Writes backup-compare.json next to the cache.
"""
import hashlib
import json
import os
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import store

OUT = store.CACHE.parent / "backup-compare.json"
SKIP_FILES = {".ds_store", "thumbs.db", "desktop.ini", ".videofinder.db", ".videofinder.lock",
              ".videofinder-user.json"}
FP = 256 << 10


def key(rel: str) -> str:
    # NAS file names come back NFC or NFD depending on who wrote them; case isn't meaningful.
    return unicodedata.normalize("NFC", rel).casefold()


def listing(root: Path, log=print) -> dict:
    """{relative path: size} for every file under root, walking folders in parallel."""
    out = {}
    def walk(d: Path):
        files, dirs = {}, []
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.name.startswith(".") or e.name.startswith("._") or e.name.startswith("@"):
                        continue  # hidden, AppleDouble, NAS thumbnail folders (@eaDir)
                    try:
                        if e.is_dir(follow_symlinks=False):
                            dirs.append(Path(e.path))
                        elif e.is_file(follow_symlinks=False) and e.name.lower() not in SKIP_FILES:
                            files[os.path.relpath(e.path, root)] = e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError as err:
            log(f"  can't read {d}: {err}")
        return files, dirs
    todo = [root]
    with ThreadPoolExecutor(16) as pool:
        while todo:
            results = list(pool.map(walk, todo))
            todo = []
            for files, dirs in results:
                out.update(files)
                todo += dirs
    return out


def fingerprint(path, size) -> str:
    h = hashlib.sha1(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(FP))
        if size > FP:
            f.seek(max(FP, size - FP))
            h.update(f.read(FP))
    return h.hexdigest()


def compare(backup: Path, main: Path, log=lambda m: print(m, flush=True)):
    t0 = time.time()
    log(f"Listing {backup}…")
    b = listing(backup, log)
    log(f"  {len(b)} files, {sum(b.values()) / 1e12:.2f} TB, {time.time() - t0:.0f}s")
    t1 = time.time()
    log(f"Listing {main}…")
    m = listing(main, log)
    log(f"  {len(m)} files, {sum(m.values()) / 1e12:.2f} TB, {time.time() - t1:.0f}s")
    deleted = deleted_log(main)

    by_path = {key(r): s for r, s in m.items()}
    by_name = {}
    by_size = {}
    for r, s in m.items():
        by_name.setdefault((key(Path(r).name), s), []).append(r)
        by_size.setdefault(s, []).append(r)
    found_main = set()
    status = {}
    unsure = []
    for r, s in b.items():
        k = key(r)
        if by_path.get(k) == s:
            status[r] = ("same", r)
        elif (key(Path(r).name), s) in by_name:
            status[r] = ("moved", by_name[(key(Path(r).name), s)][0])
        elif k in deleted:
            status[r] = ("deleted", deleted[k])
        elif s in by_size and s > 0:
            unsure.append(r)
            continue
        else:
            status[r] = ("missing", None)
    # Same size, other name: compare fingerprints (a few hundred KB of each file).
    log(f"{len(unsure)} files only match by size: checking fingerprints…")
    def settle(r):
        s = b[r]
        try:
            fb = fingerprint(backup / r, s)
            for cand in by_size[s][:5]:
                if fingerprint(main / cand, s) == fb:
                    return r, ("renamed", cand)
        except OSError:
            pass
        return r, ("deleted", deleted[key(r)]) if key(r) in deleted else ("missing", None)
    with ThreadPoolExecutor(8) as pool:
        for r, st in pool.map(settle, unsure):
            status[r] = st
    for r, (st, here) in status.items():
        if here and st != "deleted":
            found_main.add(key(here))
    not_backed = {r: s for r, s in m.items() if key(r) not in found_main}  # new since the last backup
    counts = {}
    for st, _ in status.values():
        counts[st] = counts.get(st, 0) + 1
    report = {
        "backup": str(backup), "main": str(main), "when": time.time(), "seconds": round(time.time() - t0),
        "counts": counts, "backupFiles": len(b), "mainFiles": len(m),
        "missing": sorted([{"path": r, "size": b[r]} for r, (st, _) in status.items() if st == "missing"],
                          key=lambda x: x["path"]),
        "deleted": sorted([{"path": r, "size": b[r], "why": w} for r, (st, w) in status.items() if st == "deleted"],
                          key=lambda x: x["path"]),
        "moved": sorted([{"path": r, "here": h} for r, (st, h) in status.items() if st in ("moved", "renamed")],
                        key=lambda x: x["path"]),
        "notBackedUp": sorted([{"path": r, "size": s} for r, s in not_backed.items()], key=lambda x: x["path"]),
    }
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(report))
    os.replace(tmp, OUT)
    log(f"Done in {report['seconds']}s: {counts}; {len(not_backed)} files here aren't on the backup")
    return report


def deleted_log(main: Path) -> dict:
    """{relative path key: why} for files deleted through Video Finder (vf.trash's log)."""
    out = {}
    p = main / ".videofinder-bin" / "deleted.jsonl"
    try:
        for line in p.read_text().splitlines():
            it = json.loads(line)
            k = key(os.path.relpath(it["original"], main))
            if it.get("restored"):
                out.pop(k, None)  # put back from the Bin
            else:
                out[k] = it.get("why") or "deleted in Video Finder"
    except (OSError, ValueError):
        pass
    return out


if __name__ == "__main__":
    compare(Path(sys.argv[1]), Path(sys.argv[2]))
