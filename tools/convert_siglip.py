"""Convert the SigLIP 2 picture and text encoders to Core ML (fp16, for the native app).

  .venv/bin/python tools/convert_siglip.py   -> models/SigLIPImage.mlpackage, models/SigLIPText.mlpackage

Outputs are L2-normalised fingerprints, so they compare directly with the ones in the index.
"""
import sys
from pathlib import Path

import coremltools as ct
import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from vf import model  # noqa: E402

OUT = Path(__file__).resolve().parent.parent / "models"


class Image(torch.nn.Module):
    def __init__(self, m):
        super().__init__()
        self.m = m

    def forward(self, x):  # x: 0..1 RGB, the -1..1 normalisation is done here
        f = self.m.encode_image(x * 2 - 1)
        return f / f.norm(dim=-1, keepdim=True)


def attention(mha, x):
    """nn.MultiheadAttention (batch first, no mask) written out with fixed sizes: newer PyTorch
    computes head_dim in a way coremltools can't convert."""
    n, d, h = 64, int(mha.embed_dim), int(mha.num_heads)  # 64 tokens, always
    q, k, v = torch.nn.functional.linear(x, mha.in_proj_weight, mha.in_proj_bias).split(d, dim=-1)
    q, k, v = (y.reshape(-1, n, h, d // h).transpose(1, 2) for y in (q, k, v))
    a = torch.softmax(q @ k.transpose(-1, -2) * (d // h) ** -0.5, dim=-1) @ v
    return mha.out_proj(a.transpose(1, 2).reshape(-1, n, d))


class Text(torch.nn.Module):
    def __init__(self, m):
        super().__init__()
        self.m = m

    def forward(self, ids):
        # open_clip's TextTransformer step by step with the sizes fixed (64 tokens, no pad mask,
        # "last" pooling), so tracing doesn't record shape reads that Core ML can't convert.
        t = self.m.text
        x = t.token_embedding(ids.long()) + t.positional_embedding
        for b in t.transformer.resblocks:
            x = x + b.ls_1(attention(b.attn, b.ln_1(x)))
            x = x + b.ls_2(b.mlp(b.ln_2(x)))
        x = t.ln_final(x)[:, -1]
        f = t.text_projection(x)
        return f / f.norm(dim=-1, keepdim=True)


def main(which):
    m, _, tok = model.load()
    m = m.float().cpu().eval()
    OUT.mkdir(exist_ok=True)
    if "image" in which:
        # timm's fused attention (scaled_dot_product_attention) converts wrong: fingerprints
        # only matched PyTorch at ~0.86 and ran at 1 frame/s. The plain version converts cleanly.
        for mod in m.visual.modules():
            if hasattr(mod, "fused_attn"):
                mod.fused_attn = False
        x = torch.rand(1, 3, 256, 256)
        traced = torch.jit.trace(Image(m).eval(), x, check_trace=False)
        ml = ct.convert(traced,
                        # Fixed batch sizes: with an open range Core ML falls back to the CPU.
                        inputs=[ct.TensorType(name="image", shape=ct.EnumeratedShapes(
                            shapes=[(1, 3, 256, 256), (8, 3, 256, 256), (16, 3, 256, 256)], default=(1, 3, 256, 256)))],
                        outputs=[ct.TensorType(name="embedding")],
                        # Full precision: at fp16 this model overflows, fingerprints matched
                        # PyTorch at only ~0.95 and the GPU ran at 1 frame/s. fp32: 1.0000, 20/s.
                        compute_precision=ct.precision.FLOAT32,
                        minimum_deployment_target=ct.target.macOS15)
        ml.short_description = "SigLIP 2 SO400M/16 @256 picture encoder (normalised, fp32)"
        ml.save(OUT / "SigLIPImage.mlpackage")
        print("image ok")
    if "text" in which:
        ids = tok(["a photo of a cat"]).int()
        traced = torch.jit.trace(Text(m).eval(), ids, check_trace=False)
        ml = ct.convert(traced,
                        inputs=[ct.TensorType(name="ids", shape=(1, 64), dtype=np.int32)],
                        outputs=[ct.TensorType(name="embedding")],
                        compute_precision=ct.precision.FLOAT16,
                        minimum_deployment_target=ct.target.macOS15)
        ml.short_description = "SigLIP 2 SO400M/16 text encoder (normalised); 64 Gemma token ids"
        ml.save(OUT / "SigLIPText.mlpackage")
        print("text ok")


if __name__ == "__main__":
    main(sys.argv[1:] or ["image", "text"])
