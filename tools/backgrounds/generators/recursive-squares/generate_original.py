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


def recursive_squares():
    # Outline the center third of each tile and the center third of each
    # surviving neighbor. Leave the tile boundaries entirely unruled.
    pitch = 306.0
    step = pitch / 3
    x = centered_wrap(X + 67, pitch)
    y = centered_wrap(Y + 39, pitch)
    x_local = centered_wrap(x, step)
    y_local = centered_wrap(y, step)
    frame = np.maximum(np.abs(x), np.abs(y))
    inset = np.maximum(np.abs(x_local), np.abs(y_local))
    central = 12.3 * line_alpha(frame - step / 2, 4.2)
    details = 9.7 * line_alpha(inset - step / 6, 3.8)
    details[frame < step / 2] = 0
    return np.maximum(central, details)


def ruled_pixels(base, seed, pattern):
    rng = np.random.default_rng(seed)
    rule = pattern()
    grain = 0.38 * rng.standard_normal((H, W), dtype=np.float32)
    channels = [
        np.rint(value + grain - weight * rule).astype(np.uint8) for value, weight in zip(base, (1.02, 1.0, 0.94))
    ]
    return np.stack(channels, axis=2)


def main():
    pixels = ruled_pixels((236, 241, 232), 612752, recursive_squares)
    path = Path(__file__).resolve().with_name("background.png")
    Image.fromarray(pixels).save(path, compress_level=7)


if __name__ == "__main__":
    main()
