"""Writes luts/SLog2SGamut-to-LC-709TypeA.cube: Sony S-Log2 / S-Gamut (a6300 picture profile 7)
with the same look as the S-Log3 clips, by turning S-Log2 into S-Log3 / S-Gamut3.Cine and
running it through Sony's SLog3SGamut3.CineToLC-709TypeA LUT.

Same "full in" convention as Sony's LUT: input is the code value as recorded (code / 1023).
Formulas from Sony's S-Log2 and S-Log3 technical summaries.

  python tools/make_slog2_lut.py
"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from vf import luts  # noqa: E402


def slog2_to_reflection(cv):
    """Code value (0-1 of 1023) -> scene reflection (0.18 = middle grey)."""
    x = (cv * 1023 - 64) / 876
    lin = np.where(x >= 0.030001222851889303,
                   219 * (10 ** ((x - 0.646596) / 0.432699) - 0.037584) / 155,
                   (x - 0.030001222851889303) / 5 * 219 / 155)
    return lin * 0.9


def reflection_to_slog3(r):
    return np.where(r >= 0.01125,
                    (420 + np.log10(np.maximum(r + 0.01, 1e-6) / 0.19) * 261.5) / 1023,
                    (r * (171.2102946929 - 95) / 0.01125 + 95) / 1023)


def to_xyz(prim, white=(0.3127, 0.3290)):
    xyz = lambda x, y: np.array([x / y, 1, (1 - x - y) / y])
    m = np.stack([xyz(*p) for p in prim], 1)
    return m * np.linalg.solve(m, xyz(*white))


S_GAMUT = [(0.730, 0.280), (0.140, 0.855), (0.100, -0.050)]
S_GAMUT3_CINE = [(0.766, 0.275), (0.225, 0.800), (0.089, -0.087)]
TO_CINE = np.linalg.solve(to_xyz(S_GAMUT3_CINE), to_xyz(S_GAMUT))


def convert(cv):
    lin = slog2_to_reflection(cv) @ TO_CINE.T
    return luts.apply(np.clip(reflection_to_slog3(np.maximum(lin, -0.01)), 0, 1), luts.SONY)


def main(size=33):
    g = np.linspace(0, 1, size)
    b, gg, r = np.meshgrid(g, g, g, indexing="ij")   # red runs fastest in a .cube
    out = np.clip(convert(np.stack([r, gg, b], -1).reshape(-1, 3)), 0, 1)
    path = luts.DIR / luts.SLOG2
    with path.open("w") as f:
        f.write(f"# Sony S-Log2/S-Gamut to Rec.709 (via S-Log3/S-Gamut3.Cine + Sony LC-709TypeA), "
                f"made by tools/make_slog2_lut.py\nLUT_3D_SIZE {size}\n")
        for row in out:
            f.write("%.6f %.6f %.6f\n" % tuple(row))
    print(path)


if __name__ == "__main__":
    main()
