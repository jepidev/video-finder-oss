from contextlib import contextmanager
"""SigLIP 2: one vector per frame, so a typed sentence can be matched to pictures."""
import json
from pathlib import Path

import numpy as np
import torch
from PIL import Image

MODEL = ("ViT-SO400M-16-SigLIP2-256", "webli")
_model = None
_loading = __import__("threading").Lock()  # the engine loads it in the background while searches wait


def device():
    return "mps" if torch.backends.mps.is_available() else "cpu"


@contextmanager
def _no_random_init():
    """Building the model fills every weight with random numbers that the checkpoint then
    overwrites: ~25 s of a 45 s start for nothing. Skip it while the model is built."""
    names = ("normal_", "uniform_", "trunc_normal_", "xavier_uniform_", "xavier_normal_",
             "kaiming_uniform_", "kaiming_normal_", "zeros_", "ones_", "constant_", "orthogonal_")
    saved_init = {n: getattr(torch.nn.init, n) for n in names if hasattr(torch.nn.init, n)}
    saved_tensor = {n: getattr(torch.Tensor, n) for n in ("normal_", "uniform_", "erfinv_", "fill_", "zero_")}
    keep = lambda t, *a, **k: t
    try:
        for n in saved_init:
            setattr(torch.nn.init, n, keep)
        for n in saved_tensor:
            setattr(torch.Tensor, n, keep)
        yield
    finally:
        for n, f in saved_init.items():
            setattr(torch.nn.init, n, f)
        for n, f in saved_tensor.items():
            setattr(torch.Tensor, n, f)


def load():
    global _model
    with _loading:
        return _load()


def _load():
    global _model
    if _model is None:
        # Offline first: the weights are cached after the first run, and asking Hugging Face
        # whether there's a newer copy doubles the engine's start (18 s instead of 9).
        import huggingface_hub.constants as hf
        import open_clip
        hf.HF_HUB_OFFLINE = True
        try:
            with _no_random_init():  # the checkpoint loaded inside replaces every weight
                model, _, preprocess = open_clip.create_model_and_transforms(*MODEL)
        except Exception:  # not downloaded yet
            hf.HF_HUB_OFFLINE = False
            with _no_random_init():
                model, _, preprocess = open_clip.create_model_and_transforms(*MODEL)
        model.eval().to(device())
        _model = (model, preprocess, open_clip.get_tokenizer(MODEL[0]))
    return _model


@torch.no_grad()
def embed_images(paths, batch=32):
    model, preprocess, _ = load()
    out = []
    for i in range(0, len(paths), batch):
        x = torch.stack([preprocess(Image.open(p).convert("RGB")) for p in paths[i:i + batch]]).to(device())
        f = model.encode_image(x)
        out.append(torch.nn.functional.normalize(f, dim=-1).float().cpu().numpy())
    return np.concatenate(out) if out else np.zeros((0, 1152), np.float32)


@torch.no_grad()
def embed_pil(images, batch=32):
    """Same as embed_images, for pictures already in memory (PIL)."""
    model, preprocess, _ = load()
    out = []
    for i in range(0, len(images), batch):
        x = torch.stack([preprocess(im.convert("RGB")) for im in images[i:i + batch]]).to(device())
        out.append(torch.nn.functional.normalize(model.encode_image(x), dim=-1).float().cpu().numpy())
    return np.concatenate(out) if out else np.zeros((0, 1152), np.float32)


@torch.no_grad()
def embed_text(texts):
    model, _, tok = load()
    f = model.encode_text(tok(texts).to(device()))
    return torch.nn.functional.normalize(f, dim=-1).float().cpu().numpy()


def embed_clip_dir(frames_dir: Path):
    """Writes clip.npy next to the frames (row i = frame i in clip.json). Skips if done."""
    out = frames_dir / "clip.npy"
    if out.exists():
        return
    meta = json.loads((frames_dir / "clip.json").read_text())
    vecs = embed_images([frames_dir / f["file"] for f in meta["frames"]])
    np.save(out, vecs.astype(np.float16))
