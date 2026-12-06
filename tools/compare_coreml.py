"""Core ML vs PyTorch SigLIP 2 on the indexed thumbnails: fingerprints, search results, speed.

  .venv/bin/python tools/compare_coreml.py
"""
import glob, io, sqlite3, sys, time
from pathlib import Path

import coremltools as ct
import numpy as np
import torch
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from vf import model, store  # noqa: E402

MODELS = Path(__file__).resolve().parent.parent / "models"
QUERIES = ["biking", "typing on the laptop", "walking in the park", "looking by the window", "cat painting",
           "macbook", "city skyline across the water", "sculpture", "ferris wheel", "talking to the camera",
           "kitchen", "car", "dog", "rain", "studio", "beanie", "sunglasses", "guitar", "night", "making coffee",
           "man with a backpack", "plants", "bed", "river", "trees"]

db = sqlite3.connect(glob.glob(str(store.CACHE / "*.db"))[0])
rows = db.execute("SELECT clip_id, thumb FROM frames ORDER BY clip_id, idx").fetchall()
clip_of = np.array([r[0] for r in rows])
imgs = np.stack([np.asarray(Image.open(io.BytesIO(r[1])).convert("RGB").resize((256, 256), Image.BICUBIC),
                            np.float32) / 255 for r in rows]).transpose(0, 3, 1, 2)
print(f"{len(imgs)} frames")

m, _, tok = model.load()
dev = model.device()
with torch.no_grad():
    t0 = time.time()
    pt_img = []
    for i in range(0, len(imgs), 32):
        f = m.encode_image(torch.from_numpy(imgs[i:i + 32] * 2 - 1).to(dev))
        pt_img.append(torch.nn.functional.normalize(f, dim=-1).float().cpu().numpy())
    pt_img = np.concatenate(pt_img)
    pt_time = time.time() - t0
    ids = tok(QUERIES)
    pt_txt = torch.nn.functional.normalize(m.encode_text(ids.to(dev)), dim=-1).float().cpu().numpy()
print(f"PyTorch (GPU): {len(imgs) / pt_time:.0f} frames/s")

txt_ml = ct.models.MLModel(str(MODELS / "SigLIPText.mlpackage"), compute_units=ct.ComputeUnit.ALL)
ml_txt = np.concatenate([txt_ml.predict({"ids": ids[i:i + 1].numpy().astype(np.int32)})["embedding"]
                         for i in range(len(QUERIES))])

results = {}
for name, cu in [("Core ML GPU", ct.ComputeUnit.CPU_AND_GPU), ("Core ML Neural Engine", ct.ComputeUnit.CPU_AND_NE),
                 ("Core ML all", ct.ComputeUnit.ALL)]:
    t0 = time.time()
    img_ml = ct.models.MLModel(str(MODELS / "SigLIPImage.mlpackage"), compute_units=cu)
    load = time.time() - t0
    img_ml.predict({"image": imgs[:16]})  # warm up
    t0 = time.time()
    out = np.concatenate([img_ml.predict({"image": imgs[i:i + 16]})["embedding"] for i in range(0, len(imgs), 16)])
    dt = time.time() - t0
    results[name] = out
    print(f"{name}: {len(imgs) / dt:.0f} frames/s (model load {load:.0f}s)")

ml_img = results["Core ML all"]
cos = (ml_img * pt_img).sum(1) / np.linalg.norm(ml_img, axis=1) / np.linalg.norm(pt_img, axis=1)
tcos = (ml_txt * pt_txt).sum(1) / np.linalg.norm(ml_txt, axis=1)
print(f"\nPicture fingerprints, Core ML vs PyTorch: similarity min {cos.min():.4f}, average {cos.mean():.5f}")
print(f"Text fingerprints: min {tcos.min():.4f}, average {tcos.mean():.5f}")

files = dict(db.execute("SELECT id, file FROM clips"))
def top_clips(I, T, q, k=8):
    s = I @ T[q]
    best = {}
    for r in np.argsort(-s):
        best.setdefault(clip_of[r], s[r])
        if len(best) == k:
            break
    return [files[c][9:14] for c in best]

same_top1 = same_top8 = 0
for q, text in enumerate(QUERIES):
    a, b = top_clips(pt_img, pt_txt, q), top_clips(ml_img, ml_txt, q)
    same_top1 += a[0] == b[0]
    same_top8 += len(set(a) & set(b))
    if a != b:
        print(f"  {text:30s} PyTorch {a}\n  {'':30s} Core ML {b}")
print(f"\nSame best clip: {same_top1}/{len(QUERIES)} searches; top-8 overlap {same_top8 / (8 * len(QUERIES)):.0%}")
