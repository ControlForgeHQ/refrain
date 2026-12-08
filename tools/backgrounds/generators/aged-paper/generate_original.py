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


def dots(rng, count, radius, tone, soft, shape=(1.0, 1.0)):
    x = rng.uniform(-6, W + 6, count)
    y = rng.uniform(-6, H + 6, count)
    r = rng.uniform(*radius, count)
    dx = r * rng.uniform(0.58, 1.25, count) * shape[0]
    dy = r * rng.uniform(0.58, 1.25, count) * shape[1]
    v = rng.uniform(*tone, count)
    image = Image.new("L", SIZE, 128)
    draw = ImageDraw.Draw(image)
    for cx, cy, a, b, value in zip(x, y, dx, dy, v):
        draw.ellipse((cx - a, cy - b, cx + a, cy + b), fill=round(128 + value))
    return np.asarray(image.filter(ImageFilter.GaussianBlur(soft))).astype(np.float32) - 128


def paper_tooth(rng, amount=1.0):
    # Follow narrow, irregular ridges in a crushed pulp height field.
    noise = field(rng, 9, 7) + 0.38 * field(rng, 4, 4)
    relief = 1 - np.tanh(1.3 * np.abs(noise))
    return amount * (7.4 * light(relief, 2, 2) + 1.65 * (relief - 0.51) + 1.7 * field(rng, 3, 3))


def aged_paper(rng):
    # Keep the honey colour and irregular paper grain of the bundled reference.
    # A shallow warm transition near the edges survives the three crops.
    shortest = np.minimum(np.minimum(X, W - 1 - X), np.minimum(Y, H - 1 - Y))
    width = 273 + 34 * field(rng, 128, 128)
    edge = np.exp(-shortest / width)
    tooth = paper_tooth(rng, 1.57)
    compressed = field(rng, 17, 13)
    tooth += 2.7 * light(compressed, 3, 3) + 1.4 * compressed
    pulp = marks(rng, 45000, (5, 22), (2, 5), (-3.14, 3.14), (-8, 8), 0.7)
    specks = dots(rng, 21000, (0.7, 2.3), (-10, 5), 0.65)
    toast = -8.2 * edge - 0.7 * field(rng, 30)
    tone = tooth + pulp + specks + toast
    return tone, 0.62 * toast + 0.28 * np.minimum(tooth + pulp, 0)


def surface_pixels(base, seed, texture, grain_strength):
    rng = np.random.default_rng(seed)
    tone, chroma = texture(rng)
    tone += grain_strength * rng.standard_normal((H, W), dtype=np.float32)
    rgb = np.empty((H, W, 3), dtype=np.uint8)
    for channel, (color, tint) in enumerate(zip(base, (0.46, 0.03, -0.72))):
        rgb[:, :, channel] = np.rint(np.clip(color + tone + tint * chroma, 0, 255))
    return rgb


def main():
    pixels = surface_pixels((242, 222, 185), 302773, aged_paper, 0.48)
    path = Path(__file__).resolve().with_name("background.png")
    Image.fromarray(pixels).save(path, compress_level=7)


if __name__ == "__main__":
    main()
