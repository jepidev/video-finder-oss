"""Corrected transcript lines -> a speech dataset (for fine-tuning Whisper later, or other apps).

    .venv/bin/python tools/export_training.py <out dir> [--language fr] [--pad 0.2]

Writes, Hugging Face `audiofolder` style (datasets.load_dataset("audiofolder", data_dir=<out>)):
  <out>/audio/<n>.wav      16 kHz mono, each corrected line with `pad` seconds on both sides
  <out>/metadata.jsonl     {"file_name": "audio/<n>.wav", "transcription", "language", "original", "source", "start", "end"}
  <out>/metadata.csv       the same columns
and prints the hours collected per language. Reads .videofinder-corrections.jsonl (vf.corrections),
the last correction of each line; the footage must be reachable (NAS mounted).
"""
import argparse
import csv
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vf import corrections  # noqa: E402
from vf.extract import tools  # noqa: E402
from vf.transcribe import audio_source  # noqa: E402

COLUMNS = ["file_name", "transcription", "language", "original", "source", "start", "end"]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out", type=Path)
    ap.add_argument("--language")
    ap.add_argument("--pad", type=float, default=0.2)
    a = ap.parse_args(argv)
    rows = [r for r in corrections.latest(corrections.read_log())
            if r.get("corrected") and (not a.language or r.get("language") == a.language)]
    (a.out / "audio").mkdir(parents=True, exist_ok=True)
    meta, hours, missing = [], {}, 0
    for n, r in enumerate(sorted(rows, key=lambda r: (r["path"], r["s"])), 1):
        src = Path(r["path"])
        if not src.exists():
            missing += 1
            continue
        start = max(0.0, float(r["s"]) - a.pad)
        length = float(r["e"]) - float(r["s"]) + 2 * a.pad
        name = f"audio/{n:06d}.wav"
        proc = subprocess.run([tools()[0], "-v", "error", "-nostdin", "-y", "-ss", f"{start:.3f}", "-t", f"{length:.3f}",
                               "-i", str(audio_source(src)), "-map", "0:a:0", "-ac", "1", "-ar", "16000",
                               "-c:a", "pcm_s16le", str(a.out / name)], capture_output=True, text=True)
        if proc.returncode != 0:
            missing += 1
            continue
        meta.append({"file_name": name, "transcription": r["corrected"], "language": r.get("language"),
                     "original": r.get("original"), "source": r["path"], "start": r["s"], "end": r["e"]})
        hours[r.get("language")] = hours.get(r.get("language"), 0) + length / 3600
    with open(a.out / "metadata.jsonl", "w") as f:
        for m in meta:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")
    with open(a.out / "metadata.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(meta)
    print(f"{len(meta)} lines exported to {a.out}" + (f" ({missing} skipped: file not reachable)" if missing else ""))
    for lang, h in sorted(hours.items(), key=lambda x: str(x[0])):
        print(f"  {lang}: {h:.3f} h")


if __name__ == "__main__":
    main()
