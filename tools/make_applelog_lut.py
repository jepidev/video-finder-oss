"""Writes luts/AppleLog-to-Rec709.cube: iPhone 15 Pro+ Apple Log footage as normal Rec.709, for
playback, thumbnails and the description model.

Apple Log signal -> scene light (inverse of the curve in Apple's "Apple Log Profile" paper) ->
Rec.2020 to Rec.709 colours -> soft highlight roll-off -> Rec.709 camera curve. Mid grey (18%)
lands where a normal Rec.709 clip puts it.

  python tools/make_applelog_lut.py
"""
from pathlib import Path

import numpy as np

# Apple Log Profile constants.
R0, RT, C = -0.05641088, 0.01, 47.28711236
BETA, GAMMA, DELTA = 0.00964052, 0.08550479, 0.69336945
PT = C * (RT - R0) ** 2  # signal where the curve turns from square to log

EXPOSURE = 1.0
KNEE = 0.7    # display highlights above this roll off instead of clipping
TO_709 = np.array([[1.6605, -0.5876, -0.0728],
                   [-0.1246, 1.1329, -0.0083],
                   [-0.0182, -0.1006, 1.1187]])
TO_2020 = np.array([[0.6274, 0.3293, 0.0433],
                    [0.0691, 0.9195, 0.0114],
                    [0.0164, 0.0880, 0.8956]])
SIZE = 33


def scene_light(p):
    return np.where(p >= PT, 2.0 ** ((p - DELTA) / GAMMA) - BETA,
                    np.where(p >= 0, np.sqrt(np.maximum(p, 0) / C) + R0, R0))


def rec709(l):
    return np.where(l < 0.018, 4.5 * l, 1.099 * np.power(np.maximum(l, 0.018), 0.45) - 0.099)


def convert(rgb):
    lin = np.clip(scene_light(rgb), 0, None) * EXPOSURE
    lin = np.clip(lin @ TO_709.T, 0, None)
    # Scene light runs well past 1.0 in Apple Log: compress it smoothly toward white.
    over = lin > KNEE
    lin = np.where(over, KNEE + (1 - KNEE) * (1 - np.exp(-(lin - KNEE) / (1 - KNEE))), lin)
    return np.clip(rec709(lin), 0, 1)


def unrec709(v):
    return np.where(v < 0.081, v / 4.5, np.power((v + 0.099) / 1.099, 1 / 0.45))


def write(path, title, out):
    lines = [f'TITLE "{title}"', f"LUT_3D_SIZE {SIZE}"]
    lines += [f"{a:.6f} {c:.6f} {d:.6f}" for a, c, d in out]
    path.write_text("\n".join(lines) + "\n")


def main():
    g = np.linspace(0, 1, SIZE)
    b, gg, r = np.meshgrid(g, g, g, indexing="ij")  # red runs fastest in a .cube
    rgb = np.stack([r, gg, b], -1).reshape(-1, 3)
    out = convert(rgb)
    luts = Path(__file__).resolve().parent.parent / "luts"
    path = luts / "AppleLog-to-Rec709.cube"
    write(path, "Apple Log to Rec.709 (Video Finder)", out)
    # The Mac player reads Apple Log in Rec.2020 (the file's tag): it looks this one up in that
    # space and converts the result back from it, so the same Rec.709 picture is given as Rec.2020.
    in2020 = np.clip(rec709(np.clip(unrec709(out) @ TO_2020.T, 0, 1)), 0, 1)
    write(luts / "AppleLog-to-Rec709-in2020.cube", "Apple Log to Rec.709, as Rec.2020 (Video Finder Mac player)", in2020)
    print(path, "grey 18% ->", float(convert(np.array([[0.4882] * 3]))[0, 0]))


if __name__ == "__main__":
    main()
