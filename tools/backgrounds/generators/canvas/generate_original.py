from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

W, H = SIZE = (3840, 2400)
X = np.arange(W, dtype=np.float32)[None, :]
Y = np.arange(H, dtype=np.float32)[:, None]


def field(rng, sx, sy=None):
    """Interpolated noise used for thread variation and fine material tooth."""
    sy = sx if sy is None else sy
    nx = max(1, round(W / sx))
    ny = max(1, round(H / sy))
    knots = rng.standard_normal((ny + 4, nx + 4), dtype=np.float32)
    return np.array(Image.fromarray(knots).resize(SIZE, Image.Resampling.BICUBIC, box=(2, 2, nx + 2, ny + 2)))


def light(height, dx=1, dy=2):
    """Small directional slope across native pixels, with no cast shadows."""
    left = np.roll(height, dx, axis=1)
    upper = np.roll(height, dy, axis=0)
    left[:, :dx] = height[:, :dx]
    upper[:dy, :] = height[:dy, :]
    return 0.35 * (left - height) + 0.65 * (upper - height)


def marks(rng, count, lengths, widths, angles, tones, soft=0.0):
    """Render many short curved deposits without repeating a texture tile."""
    spans = rng.uniform(*lengths, count)
    directions = rng.uniform(*angles, count)
    xs = rng.uniform(-lengths[1], W + lengths[1], count)
    ys = rng.uniform(-lengths[1], H + lengths[1], count)
    dxs = spans * np.cos(directions)
    dys = spans * np.sin(directions)
    bends = rng.uniform(-0.22, 0.22, count)
    values = rng.uniform(*tones, count)
    line_widths = rng.integers(widths[0], widths[1] + 1, count)
    image = Image.new("L", SIZE, 128)
    draw = ImageDraw.Draw(image)
    for x, y, dx, dy, bend, value, width in zip(xs, ys, dxs, dys, bends, values, line_widths):
        points = (
            (x, y),
            (x + dx * 0.23 - dy * bend * 0.7, y + dy * 0.23 + dx * bend * 0.7),
            (x + dx * 0.56 - dy * bend, y + dy * 0.56 + dx * bend),
            (x + dx * 0.83 - dy * bend * 0.43, y + dy * 0.83 + dx * bend * 0.43),
            (x + dx, y + dy),
        )
        for a, b, weight in zip(points, points[1:], (0.48, 1, 0.93, 0.42)):
            draw.line((a, b), fill=round(128 + value * weight), width=int(width))
    if soft:
        image = image.filter(ImageFilter.GaussianBlur(soft))
    return np.asarray(image).astype(np.float32) - 128


def yarn_coords(rng, pitch_x, pitch_y, irregularity):
    # Jitter the position of each yarn and allow a small drift along its path.
    nx = round(W / pitch_x) + 4
    ny = round(H / pitch_y) + 4
    xpos = np.cumsum(pitch_x * (1 + rng.uniform(-irregularity, irregularity, nx))) - 2 * pitch_x
    ypos = np.cumsum(pitch_y * (1 + rng.uniform(-irregularity, irregularity, ny))) - 2 * pitch_y
    warp = np.interp(X, xpos, np.arange(nx)).astype(np.float32) + 0.48 * irregularity * field(rng, 36, 83)
    weft = np.interp(Y, ypos, np.arange(ny)).astype(np.float32) + 0.48 * irregularity * field(rng, 76, 32)
    warp_center = np.floor(warp + 0.5)
    weft_center = np.floor(weft + 0.5)
    return warp - warp_center, weft - weft_center, warp_center + weft_center


def canvas(rng):
    u, v, crossings = yarn_coords(rng, 15.6, 15.1, 0.16)
    # Smooth rounded tops crest at alternate crossings in a plain weave.
    ww = np.exp(-9.6 * u**2)
    ff = np.exp(-10.6 * v**2)
    crest = np.cos(np.pi * crossings)
    warp = ww * (0.91 + 0.45 * crest * np.cos(np.pi * v) + 0.10 * field(rng, 11, 57))
    weft = ff * (0.92 - 0.46 * crest * np.cos(np.pi * u) + 0.10 * field(rng, 64, 11))
    top = np.maximum(warp, weft)
    yarn_fuzz = 0.95 * field(rng, 2.8, 3.1)
    tone = 15.4 * (top - 0.74) + 33 * light(top, 2, 2) + yarn_fuzz
    tone += marks(rng, 21000, (3, 16), (1, 3), (-0.22, 0.22), (-9, 7), 0.65)
    tone += marks(rng, 17000, (3, 16), (1, 3), (1.35, 1.79), (-7, 8), 0.65)
    return tone, 0


def surface_pixels(base, seed, texture, grain_strength):
    rng = np.random.default_rng(seed)
    tone, chroma = texture(rng)
    tone += grain_strength * rng.standard_normal((H, W), dtype=np.float32)
    rgb = np.empty((H, W, 3), dtype=np.uint8)
    for channel, (color, tint) in enumerate(zip(base, (0.46, 0.03, -0.72))):
        rgb[:, :, channel] = np.rint(np.clip(color + tone + tint * chroma, 0, 255))
    return rgb


def main():
    pixels = surface_pixels((236, 230, 221), 302774, canvas, 0.48)
    path = Path(__file__).resolve().with_name("background.png")
    Image.fromarray(pixels).save(path, compress_level=7)


if __name__ == "__main__":
    main()
