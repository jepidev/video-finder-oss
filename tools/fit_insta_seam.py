"""Measure how far an Insta360 camera's two lenses are off where they meet, from frames of its
.lrv previews (the overlap ring, edges only, mean over many clips), and print the 7 numbers for
vf/insta_seam.json: rotation of lens 2 (x, y, z degrees), each lens's size, each lens's edge curve.

  python tools/fit_insta_seam.py <folder of frames>
"""
import numpy as np, sys, glob, itertools
from PIL import Image
S = sys.argv[1]  # a folder of frames (PNG) grabbed from the camera's .lrv previews
imgs = [np.asarray(Image.open(p).convert("L"), np.float32) / 255 for p in sorted(glob.glob(f"{S}/h*.png"))]
H, W = imgs[0].shape; k = W / 11904.0
c1 = np.array([2982.92 * k, 2984.80 * k]); r1 = 2886.87 * k
c2 = np.array([8932.53 * k, 2981.52 * k]); r2 = 2903.18 * k
def grad(im):  # edges, so the two lenses' different exposure doesn't count
    gx = np.zeros_like(im); gy = np.zeros_like(im)
    gx[:, 1:-1] = im[:, 2:] - im[:, :-2]; gy[1:-1] = im[2:] - im[:-2]
    return np.hypot(gx, gy)
G = [grad(im) for im in imgs]
def sample(im, x, y):
    x = np.clip(x, 0, W - 1.001); y = np.clip(y, 0, H - 1.001)
    x0, y0 = x.astype(int), y.astype(int); fx, fy = x - x0, y - y0
    return (im[y0, x0] * (1 - fx) + im[y0, x0 + 1] * fx) * (1 - fy) + (im[y0 + 1, x0] * (1 - fx) + im[y0 + 1, x0 + 1] * fx) * fy
# the overlap ring: 86..94 degrees from lens 1's axis, all the way around
ph = np.linspace(0, 2 * np.pi, 1440, endpoint=False); th = np.radians(np.linspace(86, 94, 33))
TH, PH = np.meshgrid(th, ph, indexing="ij")
D = np.stack([np.sin(TH) * np.cos(PH), np.sin(TH) * np.sin(PH), np.cos(TH)], -1).reshape(-1, 3)
def px(d, c, r, slope=0.0):  # radius r at 90 deg; slope bends it near the edge
    t = np.arccos(np.clip(d[:, 2], -1, 1)); p = np.arctan2(d[:, 1], d[:, 0])
    u = t / (np.pi / 2); rr = r * u * (1 + slope * (u - 1))
    return c[0] + rr * np.cos(p), c[1] - rr * np.sin(p)
def R(ax, ay, az):
    ax, ay, az = np.radians([ax, ay, az])
    Rx = np.array([[1, 0, 0], [0, np.cos(ax), -np.sin(ax)], [0, np.sin(ax), np.cos(ax)]])
    Ry = np.array([[np.cos(ay), 0, np.sin(ay)], [0, 1, 0], [-np.sin(ay), 0, np.cos(ay)]])
    Rz = np.array([[np.cos(az), -np.sin(az), 0], [np.sin(az), np.cos(az), 0], [0, 0, 1]])
    return Rz @ Ry @ Rx
def score(p):
    ax, ay, az, s1, s2, a1, a2 = p
    x1 = px(D, c1, r1 * s1, a1)
    d2 = (D * np.array([-1, 1, -1])) @ R(ax, ay, az).T
    x2 = px(d2, c2, r2 * s2, a2)
    e = np.concatenate([np.abs(sample(g, *x1) - sample(g, *x2)) for g in G])
    return float(e.mean())
p = [0.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0]
base = best = score(p)
steps = [1.0, 1.0, 1.0, 0.02, 0.02, 0.1, 0.1]
for f in (1.0, 0.5, 0.25):
    improved = True
    while improved:
        improved = False
        for i in range(7):
            for sgn in (-1, 1):
                q = list(p); q[i] += sgn * steps[i] * f
                m = score(q)
                if m < best - 1e-5:
                    best, p, improved = m, q, True
print(f"now {base:.4f} -> fitted {best:.4f} ({(1 - best / base) * 100:.0f}% less): rotate {p[0]:+.2f} {p[1]:+.2f} {p[2]:+.2f} deg, sizes {p[3]:.3f}/{p[4]:.3f}, edge curves {p[5]:+.2f}/{p[6]:+.2f}")
np.save(f"{S}/fit7.npy", np.array(p))
