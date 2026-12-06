"""Marks iPhone clips that were recorded in Apple Log, in indexes made before Video Finder knew
about it (new indexes read it themselves, vf/extract.py). Only reads each clip's header.

  python tools/mark_apple_log.py /Volumes/.../Photos/2023 /Volumes/.../Photos/2024 ...
"""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from vf import luts  # noqa: E402

FFPROBE = "/opt/homebrew/bin/ffprobe"


def colours(path: Path):
    out = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=color_primaries,color_transfer", "-of", "json", str(path)],
                         capture_output=True, text=True, timeout=60).stdout
    s = (json.loads(out or "{}").get("streams") or [{}])[0]
    return s.get("color_primaries"), s.get("color_transfer")


def main(roots):
    marked = 0
    for root in roots:
        for db_path in sorted(Path(root).rglob(".videofinder.db")):
            db = sqlite3.connect(db_path, timeout=60)
            rows = db.execute("SELECT id, file FROM clips WHERE camera LIKE 'Apple%' AND gamma IS NULL").fetchall()
            hits = []
            for cid, file in rows:
                try:
                    primaries, transfer = colours(db_path.parent / file)
                except Exception:
                    continue
                if luts.apple_gamma("Apple", primaries, transfer):
                    hits.append(cid)
            if hits:
                with db:
                    db.executemany("UPDATE clips SET gamma = 'Apple Log' WHERE id = ?", [(c,) for c in hits])
                print(f"{db_path.parent}: {len(hits)} of {len(rows)} iPhone clips are Apple Log", flush=True)
                marked += len(hits)
            db.close()
    print(f"done: {marked} clips marked Apple Log")


if __name__ == "__main__":
    main(sys.argv[1:])
