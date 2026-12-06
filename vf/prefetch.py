"""Download every model once (SigLIP 2, CLAP, Qwen3-VL ~10 GB) so the first analysis doesn't stall.

  .venv/bin/python -m vf.prefetch
"""
from . import audio, caption, model

if __name__ == "__main__":
    print("SigLIP 2 (search by picture)…", flush=True)
    model.load()
    print("CLAP (search by sound)…", flush=True)
    audio.load()
    print("Qwen3-VL (descriptions)…", flush=True)
    caption.load()
    print("models ready")
