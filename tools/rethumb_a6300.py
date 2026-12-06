"""Re-reads the thumbnails of a6300 S-Log3 clips flat (as recorded) from the video, at the same
frame times. Their LUT is now the a6300's own, applied when shown; an earlier --refresh-meta
had baked Sony's into them.

  python tools/rethumb_a6300.py <folder with .videofinder.db>...
"""
import io
import subprocess
import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from vf import luts, store  # noqa: E402
from vf.extract import tools  # noqa: E402
from vf.index import THUMB_WIDTH  # noqa: E402


def frame(path: Path, t: float) -> bytes:
    raw = subprocess.run([tools()[0], "-v", "error", "-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1",
                          "-f", "image2pipe", "-c:v", "png", "-"], capture_output=True, timeout=120).stdout
    im = Image.open(io.BytesIO(raw)).convert("RGB")
    im.thumbnail((THUMB_WIDTH, THUMB_WIDTH))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=72)
    return buf.getvalue()


def main(folders):
    for folder in map(Path, folders):
        with store.Lock(folder):
            local = store.pull(folder)
            if not local:
                continue
            db = store.connect(local)
            clips = db.execute("SELECT id, file FROM clips WHERE camera=? AND gamma LIKE 's-log3%'",
                               (luts.A6300,)).fetchall()
            for cid, file in clips:
                for idx, t in db.execute("SELECT idx, t FROM frames WHERE clip_id=?", (cid,)).fetchall():
                    db.execute("UPDATE frames SET thumb=? WHERE clip_id=? AND idx=?", (frame(folder / file, t), cid, idx))
            db.commit()
            db.close()
            if clips:
                store.push(folder, local)
            print(f"{folder}: {len(clips)} clips", flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
