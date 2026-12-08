from pathlib import Path

import numpy as np
from PIL import Image

W, H = (3840, 2400)
X = np.arange(W, dtype=np.float32)[None, :]
Y = np.arange(H, dtype=np.float32)[:, None]


def centered_wrap(value, period):
    return (value + period / 2) % period - period / 2


def line_alpha(distance, width):
    return np.clip((width + 1) / 2 - np.abs(distance), 0, 1)


def isometric_grid():
    # The three line families have the same perpendicular spacing and
    # share vertices. Max coverage gives junctions the same ink as lines.
    side = 125
    spacing = side * np.sqrt(3) / 2
    x = (X + 17) * np.sqrt(3) / 2
    y = Y + 41
    alpha = line_alpha(centered_wrap(y, spacing), 3.8)
    for diagonal in (x - y / 2, x + y / 2):
        alpha = np.maximum(alpha, line_alpha(centered_wrap(diagonal, spacing), 3.8))
    return 11.3 * alpha


def ruled_pixels(base, seed, pattern):
    rng = np.random.default_rng(seed)
    rule = pattern()
    grain = 0.38 * rng.standard_normal((H, W), dtype=np.float32)
    channels = [
        np.rint(value + grain - weight * rule).astype(np.uint8) for value, weight in zip(base, (1.02, 1.0, 0.94))
    ]
    return np.stack(channels, axis=2)


def main():
    pixels = ruled_pixels((239, 236, 243), 612751, isometric_grid)
    path = Path(__file__).resolve().with_name("background.png")
    Image.fromarray(pixels).save(path, compress_level=7)


if __name__ == "__main__":
    main()
