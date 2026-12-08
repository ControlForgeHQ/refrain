from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

W, H = SIZE = (3840, 2400)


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


def limestone(rng):
    grain = dots(rng, 132000, (0.9, 4.2), (-15, 14), 0.78)
    chips = dots(rng, 19000, (2.4, 7.0), (-26, 13), 1.1)
    fine = field(rng, 4, 3.7)
    tone = grain + chips + 1.8 * fine + 2.3 * light(fine, 1, 1)
    return tone, 0.22 * chips


def surface_pixels(base, seed, texture, grain_strength):
    rng = np.random.default_rng(seed)
    tone, chroma = texture(rng)
    tone += grain_strength * rng.standard_normal((H, W), dtype=np.float32)
    rgb = np.empty((H, W, 3), dtype=np.uint8)
    for channel, (color, tint) in enumerate(zip(base, (0.46, 0.03, -0.72))):
        rgb[:, :, channel] = np.rint(np.clip(color + tone + tint * chroma, 0, 255))
    return rgb


def main():
    pixels = surface_pixels((225, 225, 220), 302779, limestone, 0.48)
    path = Path(__file__).resolve().with_name("background.png")
    Image.fromarray(pixels).save(path, compress_level=7)


if __name__ == "__main__":
    main()
