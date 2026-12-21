"""Draw the Reelmaker Studio icon (launcher/reelmaker.ico, plus a 512 px PNG preview).

A graphite tile with the Studio's one accent (#e8b04a): a 9:16 reel frame with film
sprocket holes down both edges and a play triangle. Small sizes drop the sprocket holes,
which would only blur. Run: python launcher/make_icon.py
"""
from pathlib import Path

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
AC, AC_HI = (232, 176, 74), (244, 202, 120)        # studio.css --ac, and a lighter top for the frame
TOP, BOT = (44, 44, 44), (18, 18, 18)               # tile gradient (graphite)
INK = (20, 16, 8)                                    # play mark and holes: --on-ac, near black


def lerp(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def draw(size: int) -> Image.Image:
    S = 8                                            # supersample, then downscale for clean edges
    n = size * S
    u = n / 256                                      # design units: a 256 grid
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))

    # tile: rounded square with a vertical graphite gradient and a faint rim
    grad = Image.new("RGBA", (n, n))
    gd = ImageDraw.Draw(grad)
    for y in range(n):
        gd.line([(0, y), (n, y)], fill=lerp(TOP, BOT, y / (n - 1)) + (255,))
    mask = Image.new("L", (n, n), 0)
    pad = 8 * u
    ImageDraw.Draw(mask).rounded_rectangle([pad, pad, n - pad, n - pad], radius=56 * u, fill=255)
    img.paste(grad, (0, 0), mask)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([pad, pad, n - pad, n - pad], radius=56 * u, outline=(70, 70, 70, 255), width=max(1, round(3 * u)))

    # the reel: a 9:16 frame in the accent, lighter at the top
    fw, fh = (108 * u, 192 * u) if size >= 40 else (132 * u, 204 * u)   # bolder when tiny
    x0, y0 = (n - fw) / 2, (n - fh) / 2
    frame = Image.new("RGBA", (n, n))
    fd = ImageDraw.Draw(frame)
    for y in range(int(y0), int(y0 + fh) + 1):
        fd.line([(x0, y), (x0 + fw, y)], fill=lerp(AC_HI, AC, (y - y0) / fh) + (255,))
    fmask = Image.new("L", (n, n), 0)
    ImageDraw.Draw(fmask).rounded_rectangle([x0, y0, x0 + fw, y0 + fh], radius=20 * u, fill=255)
    img.paste(frame, (0, 0), fmask)

    # film sprocket holes down both edges (not at small sizes)
    if size >= 40:
        hw, hh, gap = 11 * u, 15 * u, 26 * u
        count = int((fh - 24 * u) // gap)
        top = y0 + (fh - (count - 1) * gap - hh) / 2
        for i in range(count):
            y = top + i * gap
            for x in (x0 + 9 * u, x0 + fw - 9 * u - hw):
                d.rounded_rectangle([x, y, x + hw, y + hh], radius=3 * u, fill=INK + (255,))

    # play triangle, optically centred (nudged right)
    cx, cy, r = n / 2 + 6 * u, n / 2, (34 if size >= 40 else 40) * u
    d.polygon([(cx - r * 0.75, cy - r), (cx - r * 0.75, cy + r), (cx + r, cy)], fill=INK + (255,))

    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
    imgs = [draw(s) for s in sizes]
    imgs[-1].save(HERE / "reelmaker.ico", sizes=[(s, s) for s in sizes], append_images=imgs[:-1])
    draw(512).save(HERE / "reelmaker_icon.png")
    print("wrote", HERE / "reelmaker.ico")


if __name__ == "__main__":
    main()
