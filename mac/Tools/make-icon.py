"""Draw the Video Finder icon (a loupe with a play triangle in the lens) -> Resources/AppIcon.icns.

  .venv/bin/python mac/Tools/make-icon.py
"""
import math
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

S = 4096                      # drawn at 4x, then scaled down for smooth edges
OUT = Path(__file__).resolve().parent.parent / "Resources"
INK = (29, 29, 31, 255)
ACCENT = (255, 92, 56, 255)


def icon() -> Image.Image:
    k = S / 1024
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    # macOS icon shape: 824x824 rounded square, soft shadow under it.
    box = [100 * k, 100 * k, 924 * k, 924 * k]
    shadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle([box[0], box[1] + 14 * k, box[2], box[3] + 14 * k], 185 * k,
                                             fill=(0, 0, 0, 70))
    img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(22 * k)))
    # White card with a faint top-to-bottom grey.
    card = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    grad = Image.new("RGBA", (S, S))
    gd = ImageDraw.Draw(grad)
    for y in range(int(box[1]), int(box[3]) + 1, 4):
        v = int(255 - 14 * (y - box[1]) / (box[3] - box[1]))
        gd.rectangle([0, y, S, y + 4], fill=(v, v, v, 255))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle(box, 185 * k, fill=255)
    card.paste(grad, (0, 0), mask)
    img.alpha_composite(card)

    d = ImageDraw.Draw(img)
    cx, cy, r, w = 455 * k, 445 * k, 215 * k, 58 * k
    # Handle at 45 degrees, from the lens edge outwards, round ends.
    a = math.radians(45)
    x0, y0 = cx + (r - w * 0.5) * math.cos(a), cy + (r - w * 0.5) * math.sin(a)  # hidden under the ring
    x1, y1 = cx + (r + 230 * k) * math.cos(a), cy + (r + 230 * k) * math.sin(a)
    hw = 92 * k
    d.line([x0, y0, x1, y1], fill=INK, width=int(hw))
    for x, y in ((x0, y0), (x1, y1)):
        d.ellipse([x - hw / 2, y - hw / 2, x + hw / 2, y + hw / 2], fill=INK)
    # Lens: light glass inside a thick dark ring.
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(246, 247, 249, 255))
    d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=INK, width=int(w))
    # Play triangle in the lens, optically centred (nudged right).
    t = 95 * k
    px = cx + t * 0.18
    d.polygon([(px - t * 0.62, cy - t * 0.78), (px - t * 0.62, cy + t * 0.78), (px + t * 0.82, cy)], fill=ACCENT)
    # A small glint on the glass.
    g = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(g).arc([cx - r * 0.72, cy - r * 0.72, cx + r * 0.72, cy + r * 0.72], 200, 250,
                          fill=(255, 255, 255, 230), width=int(18 * k))
    img.alpha_composite(g)
    return img.resize((1024, 1024), Image.LANCZOS)


def main():
    OUT.mkdir(exist_ok=True)
    big = icon()
    big.save(OUT / "AppIcon.png")
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "AppIcon.iconset"
        iconset.mkdir()
        for size in (16, 32, 128, 256, 512):
            big.resize((size, size), Image.LANCZOS).save(iconset / f"icon_{size}x{size}.png")
            big.resize((size * 2, size * 2), Image.LANCZOS).save(iconset / f"icon_{size}x{size}@2x.png")
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(OUT / "AppIcon.icns")], check=True)
    print(OUT / "AppIcon.icns")


if __name__ == "__main__":
    main()
