"""Generate experimental neutral handmade-paper layers beside this script.

Requires NumPy and Pillow. Component generation order is retained from
generate_original.py. Each component has an independent spatial scale; blur
radii are literal native canvas pixels and do not scale with geometry.
Negative tonal contributions become black RGBA alpha; positive contributions
become white RGBA alpha relative to the ivory base's headroom to white.
Highlight and shadow strengths are independently tunable; the original chromatic
adjustment remains omitted.
This layered alpha composition deliberately does not reproduce the original RGB.
After successful artwork generation, create background.yaml if absent; --yaml
writes or overwrites it without prompting. Otherwise preserve an existing manifest.
"""

import argparse
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

# Tonal strengths: finite nonnegative multipliers; zero disables that contribution.
HIGHLIGHT_STRENGTH = 1.0
SHADOW_STRENGTH = 1.0

# General: fixed native canvas pixels and deterministic random seed.
CANVAS_SIZE = (3840, 2400)
RANDOM_SEED = 302777

# Spatial scales: component geometry and padding; counts use inverse-square scaling.
# Tooth field spacing and relief offsets scale together; grain remains per-pixel.
PULP_SCALE = 1.5
FIBRE_SCALE = 2.0
MOTTLE_SCALE = 1.5
TOOTH_SCALE = 1.0

# Base: opaque 8-bit RGB.
BASE_RGB = (245, 241, 226)

# Short pulp fibres: counts and geometry at scale 1; radians and tonal levels.
# Blur is in native canvas pixels, independent of spatial scale.
PULP_COUNT = 30200
PULP_LENGTH_RANGE = (10, 47)
PULP_WIDTH_RANGE = (2, 5)
PULP_ANGLE_RANGE = (-3.14, 3.14)
PULP_TONAL_RANGE = (-21, 14)
PULP_BLUR_RADIUS = 0.60

# Long fibres: counts and geometry at scale 1; radians and tonal levels.
# Blur is in native canvas pixels, independent of spatial scale.
FIBRE_COUNT = 2900
FIBRE_LENGTH_RANGE = (30, 70)
FIBRE_WIDTH_RANGE = (1, 3)
FIBRE_ANGLE_RANGE = (-3.14, 3.14)
FIBRE_TONAL_RANGE = (-24, 12)
FIBRE_BLUR_RADIUS = 0.70

# Mottling: counts and radii at scale 1; x/y proportions and tonal levels.
# Blur is in native canvas pixels, independent of spatial scale.
MOTTLE_COUNT = 24000
MOTTLE_RADIUS_RANGE = (0.6, 3.2)
MOTTLE_TONAL_RANGE = (-14, 9)
MOTTLE_BLUR_RADIUS = 0.70
MOTTLE_SHAPE = (1.0, 1.0)

# Paper tooth: x/y spacing and relief offsets in native pixels at scale 1.
TOOTH_PRIMARY_SPACING = (9, 7)
TOOTH_SECONDARY_SPACING = (4, 4)
TOOTH_FINE_SPACING = (3, 3)
TOOTH_RELIEF_OFFSETS = (2, 2)
TOOTH_SECONDARY_WEIGHT = 0.38
TOOTH_RIDGE_SHARPNESS = 1.3
TOOTH_RELIEF_STRENGTH = 7.4
TOOTH_BODY_STRENGTH = 1.65
TOOTH_BODY_MIDPOINT = 0.51
TOOTH_FINE_STRENGTH = 1.7
TOOTH_AMPLITUDE = 1.05

# Grain: per-pixel tonal amplitude; deliberately independent of spatial scale.
GRAIN_AMPLITUDE = 0.48

# Manifest: integer opacity percentages; create if absent, overwrite with --yaml.
BASE_OPACITY = 100
TOOTH_OPACITY = 100
PULP_OPACITY = 100
FIBRE_OPACITY = 100
MOTTLE_OPACITY = 100
GRAIN_OPACITY = 100

W, H = SIZE = CANVAS_SIZE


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


def marks(rng, count, lengths, widths, angles, tones, scale, soft=0.0):
    """Scale curved deposits and their density, keeping blur in native pixels."""
    count = max(0, round(count / scale**2))
    lengths = tuple(value * scale for value in lengths)
    widths = tuple(max(1, round(value * scale)) for value in widths)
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


def dots(rng, count, radius, tone, soft, scale, shape=(1.0, 1.0)):
    """Scale mottling radii, density, and padding, keeping blur in native pixels."""
    count = max(0, round(count / scale**2))
    radius = tuple(value * scale for value in radius)
    padding = 6 * scale
    x = rng.uniform(-padding, W + padding, count)
    y = rng.uniform(-padding, H + padding, count)
    r = rng.uniform(*radius, count)
    dx = r * rng.uniform(0.58, 1.25, count) * shape[0]
    dy = r * rng.uniform(0.58, 1.25, count) * shape[1]
    v = rng.uniform(*tone, count)
    image = Image.new("L", SIZE, 128)
    draw = ImageDraw.Draw(image)
    for cx, cy, a, b, value in zip(x, y, dx, dy, v):
        draw.ellipse((cx - a, cy - b, cx + a, cy + b), fill=round(128 + value))
    return np.asarray(image.filter(ImageFilter.GaussianBlur(soft))).astype(np.float32) - 128


def paper_tooth(rng):
    # Scale the field and sample offsets together: the relief difference then
    # spans the same fraction of a ridge, retaining approximately its strength.
    primary = tuple(value * TOOTH_SCALE for value in TOOTH_PRIMARY_SPACING)
    secondary = tuple(value * TOOTH_SCALE for value in TOOTH_SECONDARY_SPACING)
    fine = tuple(value * TOOTH_SCALE for value in TOOTH_FINE_SPACING)
    dx, dy = (max(1, round(value * TOOTH_SCALE)) for value in TOOTH_RELIEF_OFFSETS)
    noise = field(rng, *primary) + TOOTH_SECONDARY_WEIGHT * field(rng, *secondary)
    relief = 1 - np.tanh(TOOTH_RIDGE_SHARPNESS * np.abs(noise))
    return TOOTH_AMPLITUDE * (
        TOOTH_RELIEF_STRENGTH * light(relief, dx, dy)
        + TOOTH_BODY_STRENGTH * (relief - TOOTH_BODY_MIDPOINT)
        + TOOTH_FINE_STRENGTH * field(rng, *fine)
    )


def texture_layers():
    """Generate components in their original RNG order, not composition order."""
    for name, scale in (
        ("PULP_SCALE", PULP_SCALE),
        ("FIBRE_SCALE", FIBRE_SCALE),
        ("MOTTLE_SCALE", MOTTLE_SCALE),
        ("TOOTH_SCALE", TOOTH_SCALE),
    ):
        if not np.isfinite(scale) or scale <= 0:
            raise ValueError(f"{name} must be finite and greater than zero")
    rng = np.random.default_rng(RANDOM_SEED)
    pulp = marks(
        rng,
        PULP_COUNT,
        PULP_LENGTH_RANGE,
        PULP_WIDTH_RANGE,
        PULP_ANGLE_RANGE,
        PULP_TONAL_RANGE,
        PULP_SCALE,
        PULP_BLUR_RADIUS,
    )
    longer = marks(
        rng,
        FIBRE_COUNT,
        FIBRE_LENGTH_RANGE,
        FIBRE_WIDTH_RANGE,
        FIBRE_ANGLE_RANGE,
        FIBRE_TONAL_RANGE,
        FIBRE_SCALE,
        FIBRE_BLUR_RADIUS,
    )
    mottles = dots(
        rng, MOTTLE_COUNT, MOTTLE_RADIUS_RANGE, MOTTLE_TONAL_RANGE, MOTTLE_BLUR_RADIUS, MOTTLE_SCALE, MOTTLE_SHAPE
    )
    tooth = paper_tooth(rng)
    grain = GRAIN_AMPLITUDE * rng.standard_normal((H, W), dtype=np.float32)
    return (
        ("tooth.png", tooth),
        ("pulp.png", pulp),
        ("fibres.png", longer),
        ("mottling.png", mottles),
        ("grain.png", grain),
    )


def save_texture(path: Path, contribution: np.ndarray) -> None:
    """Encode shadows as black and highlights as white, with nearest-even alpha."""
    for name, strength in (
        ("HIGHLIGHT_STRENGTH", HIGHLIGHT_STRENGTH),
        ("SHADOW_STRENGTH", SHADOW_STRENGTH),
    ):
        if not np.isfinite(strength) or strength < 0:
            raise ValueError(f"{name} must be finite and nonnegative")
    pixels = np.zeros((H, W, 4), dtype=np.uint8)
    # Preserve the existing direct shadow-alpha mapping at strength 1.
    pixels[:, :, 3] = np.rint(np.clip(-contribution * SHADOW_STRENGTH, 0, 255)).astype(np.uint8)
    if HIGHLIGHT_STRENGTH > 0:
        highlights = contribution > 0
        # White alpha lifts the base by alpha / 255 times its remaining headroom.
        # A single alpha cannot give equal RGB increments over a coloured base;
        # use mean RGB headroom as a neutral brightness reference. Earlier layers
        # and manifest opacity affect the actual lift in the final composition.
        headroom = max(1.0, 255.0 - float(np.mean(BASE_RGB)))
        alpha = np.rint(np.clip(contribution[highlights] * HIGHLIGHT_STRENGTH * (255.0 / headroom), 0, 255))
        pixels[highlights, :3] = 255
        pixels[highlights, 3] = alpha.astype(np.uint8)
    with Image.fromarray(pixels) as image:
        image.save(path, compress_level=7)
    print(f"Generated {path.name}")


def manifest_text() -> str:
    """Use ASSETS cover defaults and the tunable per-layer opacity percentages."""
    layers = (
        ("base.png", BASE_OPACITY),
        ("tooth.png", TOOTH_OPACITY),
        ("pulp.png", PULP_OPACITY),
        ("fibres.png", FIBRE_OPACITY),
        ("mottling.png", MOTTLE_OPACITY),
        ("grain.png", GRAIN_OPACITY),
    )
    lines = ["format: 1", "id: handmade-paper", "layers:"]
    for filename, opacity in layers:
        if type(opacity) is not int or not 0 <= opacity <= 100:
            raise ValueError(f"{filename} opacity must be an integer percentage from 0 to 100")
        lines.extend((f"  - image: {filename}", f"    opacity: {opacity}"))
    return "\n".join(lines) + "\n"


def write_manifest(path: Path) -> None:
    """Write or overwrite the manifest without prompting; the caller sets policy."""
    path.write_text(manifest_text(), encoding="utf-8")
    print(f"Generated {path.name}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--yaml",
        action="store_true",
        help="write/overwrite background.yaml without prompting (created automatically if absent)",
    )
    args = parser.parse_args()
    directory = Path(__file__).resolve().parent
    try:
        layers = texture_layers()
        with Image.new("RGB", SIZE, BASE_RGB) as base:
            base.save(directory / "base.png", compress_level=7)
        print("Generated base.png")
        for filename, contribution in layers:
            save_texture(directory / filename, contribution)
        manifest = directory / "background.yaml"
        if args.yaml or not manifest.exists():
            write_manifest(manifest)
    except (OSError, ValueError, MemoryError) as error:
        print(f"{parser.prog}: error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(f"{parser.prog}: interrupted", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
