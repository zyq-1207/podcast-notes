"""按 SVG 的几何比例渲染图标：大尺寸五柱声波，小尺寸简化为三柱，保证 16px 也清楚。"""
import numpy as np
from PIL import Image, ImageDraw
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"

STOPS = [(0.0, (255, 138, 91)), (0.55, (244, 91, 50)), (1.0, (222, 63, 23))]

BARS_FULL = [
    (9.5, 26.0, 6.5, 12.0, 3.25, 255),
    (19.5, 20.0, 6.5, 24.0, 3.25, 255),
    (29.5, 12.0, 6.5, 40.0, 3.25, 255),
    (39.5, 22.0, 6.5, 20.0, 3.25, 255),
    (49.5, 27.5, 5.0, 9.0, 2.5, 209),
]
BARS_SIMPLE = [
    (11.0, 25.0, 10.0, 14.0, 5.0, 255),
    (27.0, 12.0, 10.0, 40.0, 5.0, 255),
    (43.0, 22.0, 10.0, 20.0, 5.0, 255),
]


def render(size: int, bars, supersample: int = 6) -> Image.Image:
    S = size * supersample
    U = S / 64.0

    x0, y0 = 6 * U, 2 * U
    dx, dy = 52 * U, 60 * U
    den = dx * dx + dy * dy
    ys, xs = np.mgrid[0:S, 0:S].astype(np.float32)
    t = np.clip(((xs - x0) * dx + (ys - y0) * dy) / den, 0, 1)

    rgb = np.zeros((S, S, 3), dtype=np.float32)
    for i in range(len(STOPS) - 1):
        a, ca = STOPS[i]
        b, cb = STOPS[i + 1]
        sel = (t >= a) & (t <= b)
        f = np.where(sel, (t - a) / max(b - a, 1e-6), 0)
        for c in range(3):
            rgb[..., c] = np.where(sel, ca[c] + (cb[c] - ca[c]) * f, rgb[..., c])

    img = Image.fromarray(np.dstack([rgb, np.full((S, S), 255, np.float32)]).astype(np.uint8), "RGBA")

    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=17 * U, fill=255)
    img.putalpha(mask)

    yy = np.arange(S, dtype=np.float32) / S
    fade = np.clip(1.0 - yy / 0.72, 0, 1) ** 2.0 * 0.22
    sheen = np.zeros((S, S, 4), np.float32)
    sheen[..., :3] = 255
    sheen[..., 3] = (fade * 255)[:, None]
    sh = Image.fromarray(sheen.astype(np.uint8), "RGBA")
    sh.putalpha(Image.fromarray(np.minimum(np.array(sh.getchannel("A")), np.array(mask)).astype(np.uint8)))
    img = Image.alpha_composite(img, sh)

    layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for x, y, w, h, r, a in bars:
        d.rounded_rectangle([x * U, y * U, (x + w) * U - 1, (y + h) * U - 1], radius=r * U,
                            fill=(255, 255, 255, a))
    img = Image.alpha_composite(img, layer)
    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    APP.mkdir(parents=True, exist_ok=True)
    big = render(512, BARS_FULL)
    big.save(APP / "icon-512.png")
    render(256, BARS_FULL).save(APP / "icon-256.png")
    render(180, BARS_FULL).save(APP / "icon-180.png")

    frames = [render(s, BARS_SIMPLE if s <= 32 else BARS_FULL) for s in (256, 128, 64, 48, 32, 16)]
    frames[0].save(APP / "icon.ico", format="ICO", sizes=[(f.width, f.height) for f in frames],
                   append_images=frames[1:])
    print("生成完成：")
    for f in ("icon.ico", "icon-256.png", "icon-180.png", "icon-512.png"):
        p = APP / f
        print(f"  {f:14s} {p.stat().st_size / 1024:7.1f} KB")

    # 尺寸对照图
    canvas = Image.new("RGBA", (430, 120), (24, 26, 31, 255))
    x = 16
    src = Image.open(APP / "icon-256.png").convert("RGBA")
    for s in (16, 24, 32, 48, 64):
        im = render(s, BARS_SIMPLE if s <= 32 else BARS_FULL)
        canvas.alpha_composite(im, (x, 60 - s // 2))
        x += s + 24
    canvas.save(ROOT / "data" / "icon_sizes.png")


if __name__ == "__main__":
    main()
