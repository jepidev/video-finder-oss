"""Writes luts/a6300-SLog2-to-709.cube and luts/a6300-SLog3-to-709.cube: the a6300's log clips
made to look like its own normal (picture profile off) clips, which Sony's LC-709 TypeA doesn't.

Log -> scene light (Sony's S-Log2 / S-Log3 formulas) -> Rec.709 colours -> exposure -> Rec.709
camera curve -> highlights eased towards white (never clipped, so log's extra highlight range
shows) -> deeper shadows -> saturation. Started from a fit on clips shot minutes apart in log and
normal (same scene, light and camera), then made gentler: the fit blew out skies.

Input as recorded, "full in" like Sony's LUTs (code / 255 of the 8-bit file).

  python tools/make_a6300_luts.py
"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from vf import luts  # noqa: E402

# (exposure in stops, shadow contrast, saturation, where highlights start easing off)
SETTINGS = {
    "s-log2": (-2.3, 1.25, 1.25, 0.5),
    "s-log3": (-0.6, 1.25, 1.2, 0.5),
}
R709 = [(0.64, 0.33), (0.30, 0.60), (0.15, 0.06)]
GAMUT = {"s-log2": [(0.730, 0.280), (0.140, 0.855), (0.100, -0.050)],    # S-Gamut
         "s-log3": [(0.766, 0.275), (0.225, 0.800), (0.089, -0.087)]}    # S-Gamut3.Cine


def to_xyz(prim, white=(0.3127, 0.3290)):
    xyz = lambda x, y: np.array([x / y, 1, (1 - x - y) / y])
    m = np.stack([xyz(*p) for p in prim], 1)
    return m * np.linalg.solve(m, xyz(*white))


def reflection(cv, gamma):
    """Code value (0-1) -> scene reflection (0.18 = middle grey)."""
    if gamma == "s-log2":
        x = (cv * 1023 - 64) / 876
        return 0.9 * np.where(x >= 0.030001222851889303,
                              219 * (10 ** ((x - 0.646596) / 0.432699) - 0.037584) / 155,
                              (x - 0.030001222851889303) / 5 * 219 / 155)
    c = cv * 1023
    return np.where(c >= 171.2102946929, 10 ** ((c - 420) / 261.5) * 0.19 - 0.01,
                    (c - 95) * 0.01125 / (171.2102946929 - 95))


def convert(cv, gamma):
    stops, contrast, sat, shoulder = SETTINGS[gamma]
    lin = reflection(cv, gamma) @ np.linalg.solve(to_xyz(R709), to_xyz(GAMUT[gamma])).T
    lin = np.maximum(lin, 0) * 2 ** stops
    v = np.where(lin < 0.018, 4.5 * lin, 1.099 * np.power(np.maximum(lin, 0.018), 0.45) - 0.099)
    k = shoulder
    v = np.where(v > k, k + (1 - k) * np.tanh((v - k) / (1 - k)), v)
    p = 0.45  # below this, a power curve: deeper shadows, mids and highlights untouched
    v = np.where(v < p, p * np.power(np.maximum(v, 0) / p, contrast), v)
    y = (v @ [0.2126, 0.7152, 0.0722])[..., None]
    return np.clip(y + (v - y) * sat, 0, 1)


def main(size=33):
    g = np.linspace(0, 1, size)
    b, gg, r = np.meshgrid(g, g, g, indexing="ij")   # red runs fastest in a .cube
    grid = np.stack([r, gg, b], -1).reshape(-1, 3)
    for gamma, name in (("s-log2", luts.A6300_SLOG2), ("s-log3", luts.A6300_SLOG3)):
        path = luts.DIR / name
        with path.open("w") as f:
            f.write(f"# Sony a6300 {gamma} to its normal look, made by tools/make_a6300_luts.py\n"
                    f"LUT_3D_SIZE {size}\n")
            for row in convert(grid, gamma):
                f.write("%.6f %.6f %.6f\n" % tuple(row))
        print(path)


if __name__ == "__main__":
    main()
