from pathlib import Path

import numpy as np
from PIL import Image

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


def layers(rng, *specs):
    tone = np.zeros((H, W), dtype=np.float32)
    for amp, sx, sy in specs:
        tone += amp * field(rng, sx, sy)
    return tone


def honeycomb(rng):
    # Distance to the regular flat-top hexagonal Voronoi boundary.
    radius = 91.0
    h = radius * np.sqrt(3) / 2
    x = X + 38
    y = Y + 27
    xa = np.abs((x + 1.5 * radius) % (3 * radius) - 1.5 * radius)
    ya = np.abs((y + h) % (2 * h) - h)
    xb = np.abs(x % (3 * radius) - 1.5 * radius)
    yb = np.abs(y % (2 * h) - h)
    a = np.maximum(ya, np.sqrt(3) / 2 * xa + ya / 2)
    b = np.maximum(yb, np.sqrt(3) / 2 * xb + yb / 2)
    edge = np.clip(2.7 - (h - np.minimum(a, b)), 0, 1)
    tone = layers(rng, (0.6, 340, 290), (0.45, 9, 8), (0.38, 2, 2))
    return tone - 12.5 * edge, -0.9 * edge


def surface_pixels(base, seed, texture, grain_strength):
    rng = np.random.default_rng(seed)
    tone, chroma = texture(rng)
    tone += grain_strength * rng.standard_normal((H, W), dtype=np.float32)
    rgb = np.empty((H, W, 3), dtype=np.uint8)
    for channel, (color, tint) in enumerate(zip(base, (0.46, 0.03, -0.72))):
        rgb[:, :, channel] = np.rint(np.clip(color + tone + tint * chroma, 0, 255))
    return rgb


def main():
    pixels = surface_pixels((241, 242, 238), 371904, honeycomb, 0.55)
    path = Path(__file__).resolve().with_name("background.png")
    Image.fromarray(pixels).save(path, compress_level=7)


if __name__ == "__main__":
    main()
