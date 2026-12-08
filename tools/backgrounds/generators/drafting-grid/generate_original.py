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


def drafting(rng):
    spacing = 57
    dx = np.abs((X + 9 + spacing / 2) % spacing - spacing / 2)
    dy = np.abs((Y + 24 + spacing / 2) % spacing - spacing / 2)
    line = np.clip(1.9 - np.minimum(dx, dy), 0, 1)
    pitch = spacing * 5
    major_x = np.abs((X + 9 + pitch / 2) % pitch - pitch / 2)
    major_y = np.abs((Y + 24 + pitch / 2) % pitch - pitch / 2)
    major = np.clip(2.45 - np.minimum(major_x, major_y), 0, 1)
    rule = 7.2 * line + 4.2 * major
    tone = layers(rng, (0.65, 370, 280), (0.5, 7, 6), (0.37, 2, 2))
    return tone - rule, 0.18 * rule


def surface_pixels(base, seed, texture, grain_strength):
    rng = np.random.default_rng(seed)
    tone, chroma = texture(rng)
    tone += grain_strength * rng.standard_normal((H, W), dtype=np.float32)
    rgb = np.empty((H, W, 3), dtype=np.uint8)
    for channel, (color, tint) in enumerate(zip(base, (0.46, 0.03, -0.72))):
        rgb[:, :, channel] = np.rint(np.clip(color + tone + tint * chroma, 0, 255))
    return rgb


def main():
    pixels = surface_pixels((232, 239, 242), 371908, drafting, 0.55)
    path = Path(__file__).resolve().with_name("background.png")
    Image.fromarray(pixels).save(path, compress_level=7)


if __name__ == "__main__":
    main()
