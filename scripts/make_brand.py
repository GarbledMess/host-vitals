"""Draw Host Vitals brand images: a chip with a heartbeat line, on a rounded badge."""
# Usage: python3 scripts/make_brand.py custom_components/host_vitals/brand  (needs Pillow and the Inter font)
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)
S = 2048  # supersampled canvas


def lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def badge(size=S):
    top, bottom = (24, 160, 200), (14, 92, 150)
    grad = Image.new("RGB", (size, size))
    gd = ImageDraw.Draw(grad)
    for y in range(size):
        gd.line([(0, y), (size, y)], fill=lerp(top, bottom, y / (size - 1)))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, size - 1, size - 1], radius=int(size * 0.22), fill=255
    )
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    img.paste(grad, (0, 0), mask)
    return img


def draw_glyph(img, white=(255, 255, 255, 255), pulse=(255, 255, 255, 255)):
    d = ImageDraw.Draw(img)
    size = img.size[0]
    u = size / 100
    w = int(4.2 * u)
    # chip body
    x0, y0, x1, y1 = 24 * u, 24 * u, 76 * u, 76 * u
    d.rounded_rectangle([x0, y0, x1, y1], radius=int(7 * u), outline=white, width=w)
    # pins on all four sides
    for p in (36, 50, 64):
        c = p * u
        d.line([(c, 12 * u), (c, y0)], fill=white, width=w)
        d.line([(c, y1), (c, 88 * u)], fill=white, width=w)
        d.line([(12 * u, c), (x0, c)], fill=white, width=w)
        d.line([(x1, c), (88 * u, c)], fill=white, width=w)
    for p in (36, 50, 64):
        c = p * u
        r = w * 0.5
        for cx, cy in ((c, 12 * u), (c, 88 * u), (12 * u, c), (88 * u, c)):
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=white)
    # heartbeat line inside the chip
    pts = [(31, 52), (40, 52), (44, 43), (49, 62), (54, 33), (59, 57), (62, 52), (69, 52)]
    pts = [(x * u, y * u) for x, y in pts]
    pw = int(5.2 * u)
    d.line(pts, fill=pulse, width=pw, joint="curve")
    r = pw / 2
    for cx, cy in (pts[0], pts[-1]):
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=pulse)


def icon():
    img = badge()
    draw_glyph(img)
    return img


def save(img, name, size):
    out = img.resize(size, Image.LANCZOS)
    out.save(OUT / name, optimize=True)


ic = icon()
save(ic, "icon.png", (256, 256))
save(ic, "icon@2x.png", (512, 512))

# Logo: icon + wordmark, landscape. Light theme text dark; dark theme text light.
font = ImageFont.truetype("/usr/share/fonts/opentype/inter/Inter-Bold.otf", 980)
text = "Host Vitals"
bbox = ImageDraw.Draw(ic).textbbox((0, 0), text, font=font)
tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
gap = int(S * 0.18)
W = S + gap + tw
for name, colour in (("logo", (33, 37, 41, 255)), ("dark_logo", (240, 244, 248, 255))):
    logo = Image.new("RGBA", (W, S), (0, 0, 0, 0))
    logo.paste(ic, (0, 0), ic)
    ImageDraw.Draw(logo).text(
        (S + gap - bbox[0], (S - th) / 2 - bbox[1]), text, font=font, fill=colour
    )
    h1, h2 = 256, 512
    save(logo, f"{name}.png", (round(W * h1 / S), h1))
    save(logo, f"{name}@2x.png", (round(W * h2 / S), h2))
