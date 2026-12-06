"""Writes luts/HLG-Rec2020-to-Rec709.cube: Rec.2100 HLG footage (Sony a7 III, iPhone HDR, DJI HLG)
as normal Rec.709 for thumbnails and the description model.

HLG signal -> scene light (inverse OETF) -> display light (OOTF, system gamma 1.2) -> HLG's
reference white (75% signal) placed just under SDR white -> Rec.2020 to Rec.709 colours ->
soft highlight roll-off -> BT.1886 (gamma 2.4) encoding. Formulas from ITU-R BT.2100 / BT.2408.

  python tools/make_hlg_lut.py
"""
from pathlib import Path

import numpy as np

A, B, C = 0.17883277, 0.28466892, 0.55991073
GAMMA = 1.2
WHITE = 0.9   # SDR level for HLG reference white (BT.2408 puts it at 75% HLG)
KNEE = 0.8    # highlights above this roll off instead of clipping
TO_709 = np.array([[1.6605, -0.5876, -0.0728],
                   [-0.1246, 1.1329, -0.0083],
                   [-0.0182, -0.1006, 1.1187]])


def scene_light(e):
    return np.where(e <= 0.5, e * e / 3, (np.exp((e - C) / A) + B) / 12)


def ref_white():
    e = scene_light(np.array(0.75))
    return float(e ** GAMMA)


def convert(rgb):
    lin = scene_light(rgb)
    ys = lin @ np.array([0.2627, 0.6780, 0.0593])
    disp = lin * np.maximum(ys, 1e-6)[..., None] ** (GAMMA - 1)
    disp = disp * (WHITE / ref_white())
    disp = np.clip(disp @ TO_709.T, 0, None)
    over = disp > KNEE
    disp = np.where(over, KNEE + (1 - KNEE) * (1 - np.exp(-(disp - KNEE) / (1 - KNEE))), disp)
    return np.clip(disp, 0, 1) ** (1 / 2.4)


def main(size=33):
    g = np.linspace(0, 1, size)
    b, gg, r = np.meshgrid(g, g, g, indexing="ij")   # red runs fastest in a .cube
    out = convert(np.stack([r, gg, b], -1).reshape(-1, 3))
    path = Path(__file__).resolve().parent.parent / "luts" / "HLG-Rec2020-to-Rec709.cube"
    with path.open("w") as f:
        f.write(f"# Rec.2100 HLG (Rec.2020) to Rec.709, made by tools/make_hlg_lut.py\nLUT_3D_SIZE {size}\n")
        for row in out:
            f.write("%.6f %.6f %.6f\n" % tuple(row))
    print(path)


if __name__ == "__main__":
    main()
