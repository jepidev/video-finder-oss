"""Index footage folders. Each folder's results go into its own `.videofinder.db` (see store.py).
Clips already in a folder's index (same size + date modified, same models) are skipped, so
re-running only analyzes new footage. Searching never touches the videos.

  python -m vf.index <folder or library root>...
  python -m vf.index --import-work <work dir> <footage folder>   (pack an already-analyzed clip dir)
  python -m vf.index --refresh-meta <folder>...   (re-read camera/lens/gamma, no re-analysis)
"""
import io
import os
import json
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from pathlib import Path

import numpy as np
from PIL import Image

from . import avchd, audio, luts, model, naswalk, run, store
from .extract import extract_clip, find_videos

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"
WORK = store.CACHE.parent / "work"
ROOTS_FILE = store.CACHE.parent / "roots.json"
SOUND_MIN = 0.5      # Apple sound tags below this were mostly wrong on the test clips
THUMB_WIDTH = 512
PUSH_EVERY = 300     # seconds between copies of the folder index to the NAS
EXTRACT_JOBS = 3     # clips read/decoded at the same time


def frame_sounds(windows, t):
    """Apple sound tags heard around time t (windows are 3 s, every 1.5 s)."""
    out = {}
    for w in windows:
        if w["start"] <= t + 1.0 and w["end"] >= t - 1.0:
            for k, v in w["labels"].items():
                if v >= SOUND_MIN and v > out.get(k, 0):
                    out[k] = v
    return out


def thumb(path: Path) -> bytes:
    im = Image.open(path).convert("RGB")
    im.thumbnail((THUMB_WIDTH, THUMB_WIDTH))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=72)
    return buf.getvalue()


def analyze(work: Path):
    """Run every model on one extracted clip dir (frames + audio.wav). Each step skips if done."""
    for tool in ("vision-labels", "sound-labels"):
        subprocess.run([str(BIN / tool), str(work)], check=True, stdout=subprocess.DEVNULL)
    model.embed_clip_dir(work)
    audio.embed_clip_dir(work)


def pack(db, work: Path, video: Path):
    """Move one analyzed clip dir into the folder index."""
    meta = json.loads((work / "clip.json").read_text())
    labels = {f["file"]: f["labels"] for f in json.loads((work / "labels.json").read_text())}
    windows = json.loads((work / "sounds.json").read_text()) if (work / "sounds.json").exists() else []
    frames = meta["frames"]
    cid = store.add_clip(
        db, video.name, video.stat(), meta, frames,
        thumbs=[thumb(work / f["file"]) for f in frames],
        labels=[dict(sorted(labels.get(f["file"], {}).items(), key=lambda kv: -kv[1])[:8]) for f in frames],
        sounds=[frame_sounds(windows, f["t"]) for f in frames])
    store.put_vectors(db, cid, "picture", "/".join(model.MODEL), np.load(work / "clip.npy"))
    store.put_vectors(db, cid, "sound", audio.MODEL, np.load(work / "sound.npy"))
    db.commit()


def up_to_date(db, video: Path) -> bool:
    row = store.clip_row(db, video.name)
    if not row:
        return False
    st = naswalk.stat(video)
    if row[1] != st.st_size or abs(row[2] - st.st_mtime) > 1:
        return False
    models = dict(db.execute("SELECT kind, model FROM vectors WHERE clip_id=?", (row[0],)).fetchall())
    return models.get("picture") == "/".join(model.MODEL) and models.get("sound") == audio.MODEL


def failure_mark(v: Path) -> str:
    """What a failed clip is remembered by: the file and the code that read it. A changed file,
    new models or rebuilt helper tools (bin/) try it again; otherwise it isn't re-read every run."""
    st = naswalk.stat(v)
    tools = Path(__file__).resolve().parent.parent / "bin"
    helpers = ",".join(f"{p.stat().st_mtime:.0f}" for p in sorted(tools.glob("*")) if p.is_file())
    return f"{st.st_size}:{st.st_mtime:.0f}|{'/'.join(model.MODEL)}|{audio.MODEL}|{helpers}"


def index_folder(folder: Path, videos, log=print):
    with store.Lock(folder) as lock:
        local = store.pull(folder) or store.cache_path(folder)
        local.parent.mkdir(parents=True, exist_ok=True)
        db = store.connect(local)
        failed = dict(db.execute("SELECT substr(key, 8), value FROM meta WHERE key LIKE 'failed:%'"))
        todo, skipped = [], 0
        for v in videos:
            if up_to_date(db, v):
                continue
            if v.name in failed and failed[v.name] == failure_mark(v):
                skipped += 1  # failed before, nothing changed since: not worth reading again
                continue
            todo.append(v)
        log(f"{folder}: {len(videos)} clips, {len(todo)} to analyze"
            + (f" ({skipped} that failed before skipped)" if skipped else ""))
        # Clips deleted from the folder leave the index too.
        names = {v.name for v in videos}
        # Nothing to add or remove: leave the NAS copy alone. VACUUM rewrites the file (new header
        # counter), so it would look changed to every Mac, which would then read it again.
        changed = bool(todo)
        for cid, f in db.execute("SELECT id, file FROM clips").fetchall():
            if f not in names:
                changed = True
                for t in ("frames", "vectors", "captions"):
                    db.execute(f"DELETE FROM {t} WHERE clip_id=?", (cid,))
                db.execute("DELETE FROM clips WHERE id=?", (cid,))
        # AVCHD clips indexed before their date could be read (it's inside the video stream).
        undated = [(cid, f) for cid, f in db.execute("SELECT id, file FROM clips WHERE date IS NULL OR date=''")
                   if f.lower().endswith((".mts", ".m2ts")) and f in names]
        found = 0
        for cid, f in undated:
            d = avchd.recorded(folder / f)
            if d:
                db.execute("UPDATE clips SET date=? WHERE id=?", (d, cid))
                found += 1
        if found:
            changed = True
            log(f"  dates read for {found} of {len(undated)} camcorder clips")
        db.commit()
        last_push = time.time()
        # Reading + decoding the video is the slow part: extract the next clips in parallel while
        # the current one goes through the models. Each clip gets its own work folder.
        base = WORK / store.cache_path(folder).stem
        shutil.rmtree(base, ignore_errors=True)  # leftovers from a run that was killed
        def work_dir(v):
            return base / v.stem
        def extract(v):
            run.check()
            t0 = time.time()
            return extract_clip(v, work_dir(v)), time.time() - t0
        pool = ThreadPoolExecutor(EXTRACT_JOBS)
        try:
            futures = [(v, pool.submit(extract, v)) for v in todo]
            for n, (v, fut) in enumerate(futures):
                run.check()
                run.progress(running=True, phase="index", folder=str(folder), done=n, total=len(todo), clip=v.name)
                t0 = time.time()
                try:
                    meta, took = fut.result()
                    run.check()
                    clip_dir = work_dir(v) / "frames" / meta["id"]
                    analyze(clip_dir)
                    run.check()  # paused while the models ran: drop this clip, it starts over next time
                    pack(db, clip_dir, v)
                    db.execute("DELETE FROM meta WHERE key=?", (f"failed:{v.name}",))
                    log(f"  {v.name}: {len(meta['frames'])} frames, read {took:.0f}s, models {time.time() - t0:.0f}s")
                except run.Stopped:
                    raise
                except Exception as e:  # one bad file shouldn't stop the night
                    if run.STOP.is_set():
                        raise run.Stopped()
                    log(f"  {v.name}: FAILED {e}")
                    db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"failed:{v.name}", failure_mark(v)))
                    db.commit()
                finally:
                    shutil.rmtree(work_dir(v), ignore_errors=True)
                if time.time() - last_push > PUSH_EVERY:  # other Macs see progress as it goes
                    store.push(folder, local)
                    lock.refresh()
                    last_push = time.time()
        finally:
            # Paused, crashed or done: nothing left half-made, and the index on the NAS is up to date.
            pool.shutdown(wait=False, cancel_futures=True)
            run.kill_children()
            shutil.rmtree(base, ignore_errors=True)
            db.commit()
            if changed and not run.STOP.is_set():
                db.execute("VACUUM")
            db.close()
            store.push(folder, local)  # writes only if it differs (e.g. a save that failed last time)


def remember_roots(paths):
    roots = set(json.loads(ROOTS_FILE.read_text())) if ROOTS_FILE.exists() else set()
    roots |= {str(Path(p).resolve()) for p in paths}
    ROOTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    ROOTS_FILE.write_text(json.dumps(sorted(roots), indent=1))


def refresh_meta(folder: Path):
    """Re-read camera / lens / gamma for clips already indexed (reads only metadata, no video)."""
    with store.Lock(folder):
        local = store.pull(folder)
        if not local:
            return
        db = store.connect(local)
        changed = 0
        for cid, file, camera, lens, gamma in db.execute("SELECT id, file, camera, lens, gamma FROM clips").fetchall():
            p = folder / file
            if not p.exists():
                continue
            from .extract import probe, sony_meta
            meta = {k: v for k, v in probe(p).items() if v and k in ("camera", "gamma")}
            meta.update({k: v for k, v in sony_meta(p, meta.get("camera") or camera).items()
                         if v and k in ("camera", "lens", "gamma")})
            new = (meta.get("camera") or camera, meta.get("lens") or lens, meta.get("gamma") or gamma)
            if new != (camera, lens, gamma):
                db.execute("UPDATE clips SET camera=?, lens=?, gamma=? WHERE id=?", (*new, cid))
                # New indexes bake Sony's S-Log3 LUT into the thumbnails (vf/extract.py); these
                # were stored flat, so bake it now. Other LUTs are applied when shown.
                if luts.for_clip(new[0], new[2]) == luts.SONY != luts.for_clip(camera, gamma):
                    for idx, thumb in db.execute("SELECT idx, thumb FROM frames WHERE clip_id=? AND thumb IS NOT NULL",
                                                 (cid,)).fetchall():
                        db.execute("UPDATE frames SET thumb=? WHERE clip_id=? AND idx=?",
                                   (luts.jpeg(thumb, luts.SONY), cid, idx))
                changed += 1
                print(f"  {file}: {new[0]} · {new[2]}")
        db.commit()
        db.close()
        if changed:
            store.push(folder, local)


def main(args):
    if args[:1] == ["--refresh-meta"]:
        for root in args[1:]:
            for dirpath, dirnames, files in naswalk.walk(root):
                dirnames[:] = [d for d in dirnames if not store.skip_dir(d)]
                if store.DB_NAME in files:
                    refresh_meta(Path(dirpath))
        return
    if args[:1] == ["--import-work"]:
        work, folder = Path(args[1]), Path(args[2])
        local = store.pull(folder) or store.cache_path(folder)
        local.parent.mkdir(parents=True, exist_ok=True)
        db = store.connect(local)
        for d in sorted(work.iterdir()):
            if (d / "clip.json").exists():
                video = Path(json.loads((d / "clip.json").read_text())["path"])
                pack(db, d, video)
                print(f"  {video.name}")
        db.execute("VACUUM")
        db.close()
        store.push(folder, local)
        remember_roots([folder])
        return
    remember_roots(args)
    run.install()
    try:
        from .extract import tools
        tools()  # stop now with a clear message instead of failing on every clip
    except RuntimeError as e:
        print(f"ERROR: {e}", flush=True)
        sys.exit(1)
    by_folder = defaultdict(list)
    for v in find_videos(args):
        by_folder[v.parent].append(v)
    total = sum(len(v) for v in by_folder.values())
    missing = [a for a in args if not os.path.isdir(a)]
    if missing:
        print(f"Not found (NAS not connected?): {', '.join(missing)}", flush=True)
    print(f"{total} videos in {len(by_folder)} folders" if total else f"No videos found in {', '.join(args)}", flush=True)
    try:
        for folder, videos in sorted(by_folder.items()):
            run.check()
            try:
                index_folder(folder, videos)
            except RuntimeError as e:  # locked by another Mac
                print(f"skip: {e}")
            except run.Stopped:
                raise
            except Exception as e:  # this folder next time; go on with the others
                print(f"skip: {folder}: {type(e).__name__}: {e}", flush=True)
    except run.Stopped:
        print("paused: the next run continues from here")
        run.finished(phase="index", paused=True)
        return
    run.finished(phase="index", paused=False)


if __name__ == "__main__":
    main(sys.argv[1:])
