"""CLAP: one sound vector per frame (the few seconds of audio around it), so typed words
like "keyboard typing" or "birds and wind" can be matched to what the clip sounds like.
"""
import json
import wave
from pathlib import Path

import numpy as np
import torch

MODEL = "laion/larger_clap_general"
SR = 48000
WINDOW = 6.0  # seconds of audio around each frame
_m = None


def _vec(out):
    # Newer transformers wrap the projected embedding in an output object.
    return out if torch.is_tensor(out) else out.pooler_output


def device():
    return "mps" if torch.backends.mps.is_available() else "cpu"


def load():
    global _m
    if _m is None:
        from transformers import ClapModel, ClapProcessor
        model = ClapModel.from_pretrained(MODEL).eval().to(device())
        _m = (model, ClapProcessor.from_pretrained(MODEL))
    return _m


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path)) as w:
        assert w.getframerate() == SR and w.getnchannels() == 1
        return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768


@torch.no_grad()
def embed_text(texts):
    model, proc = load()
    x = proc(text=texts, return_tensors="pt", padding=True).to(device())
    return torch.nn.functional.normalize(_vec(model.get_text_features(**x)), dim=-1).cpu().numpy()


@torch.no_grad()
def embed_clip_dir(frames_dir: Path, batch=16):
    """Writes sound.npy (row i = frame i in clip.json). Silent clips get zero vectors."""
    out = frames_dir / "sound.npy"
    if out.exists():
        return
    meta = json.loads((frames_dir / "clip.json").read_text())
    wav = frames_dir / "audio.wav"
    if not wav.exists():
        np.save(out, np.zeros((len(meta["frames"]), 512), np.float16))
        return
    audio = read_wav(wav)
    half = int(WINDOW / 2 * SR)
    chunks = []
    for f in meta["frames"]:
        c = int(f["t"] * SR)
        chunks.append(audio[max(0, c - half): c + half])
    model, proc = load()
    vecs = []
    for i in range(0, len(chunks), batch):
        x = proc(audio=chunks[i:i + batch], sampling_rate=SR, return_tensors="pt").to(device())
        v = _vec(model.get_audio_features(**x))
        vecs.append(torch.nn.functional.normalize(v, dim=-1).cpu().numpy())
    np.save(out, np.concatenate(vecs).astype(np.float16))
