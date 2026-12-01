"""Preparation of Refrain's application-owned startup information view."""

from __future__ import annotations

import io
import logging
import os
import platform
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from importlib.metadata import PackageNotFoundError, version
from importlib.resources import files
from types import MappingProxyType

from PIL import Image, ImageDraw, ImageFont

from .config import ApplicationConfiguration, LayerAnchor, PreparedImageVariantKey
from .geometry import PresentationInsets, ResolvedOutputSpecification
from .persistence import ResolvedFont
from .preparation import (
    DailyImagePreparationError,
    InternalGraphicalLayer,
    _prepare_uncommitted_literary_images,
    prepare_internal_presentation,
)
from .renderer import CompositionVisibility, LiteraryComposition

_LOGGER = logging.getLogger(__name__)
_PAPER = (255, 255, 255)
_MUTED = "#65716B"
_BUILD_VERSION = re.compile(r"v?\d{1,4}\.\d{1,4}\.\d{1,4}(?:[-+][A-Za-z0-9.-]{1,24})?\Z")
_COMMIT_HASH = re.compile(r"[0-9a-fA-F]{7,40}\Z")
_REGION_MARGIN = 64
_LAYER_SIZE = (1400, 420)
_INSETS = PresentationInsets(320, 320, 420, 420)
_MIN_SUPPORTING_FONT_SIZE = 12
_QUOTATION = (
    "“The world is already full of remarkable things; we don't necessarily need to make them louder, "
    "bigger, or more complicated. Sometimes we just need to become better at noticing them.”"
)
_ATTRIBUTION = "Forge, Refrain Development Team"


class InformationViewPreparationError(ValueError):
    """Raised when the complete information view cannot be rendered."""


def _read_font(name: str) -> ResolvedFont:
    resource = files("refrain").joinpath(
        "assets",
        "fonts",
        name,
        {
            "lora": "Lora-Regular.ttf",
            "source-sans-3": "SourceSans3-Regular.ttf",
        }[name],
    )
    with resource.open("rb") as font_file:
        data = font_file.read()
    ImageFont.truetype(io.BytesIO(data), size=12)
    return ResolvedFont(name, data)


def _read_logo(filename: str) -> Image.Image | None:
    try:
        resource = files("refrain").joinpath("assets", "branding", filename)
        with resource.open("rb") as logo_file, Image.open(logo_file) as logo:
            logo.load()
            return logo.convert("RGBA")
    except Exception as error:
        _LOGGER.warning("Branding asset %s is unavailable: %s", filename, error)
        return None


def _runtime_information() -> tuple[str | None, str | None]:
    try:
        system = platform.system()
        machine = platform.machine()
        python = ".".join(str(part) for part in sys.version_info[:3])
        operating_system = " · ".join(part for part in (system, machine) if part) or None
        runtime = f"{operating_system} · Python {python}" if operating_system else f"Python {python}"
    except Exception as error:
        _LOGGER.debug("Runtime details are unavailable: %s", error)
        runtime = None

    build = os.environ.get("REFRAIN_BUILD")
    if build is not None and not _BUILD_VERSION.fullmatch(build):
        build = None
    commit = os.environ.get("REFRAIN_COMMIT")
    if commit is not None and _COMMIT_HASH.fullmatch(commit):
        build = commit[:12]
    return runtime, build


def _application_version() -> str:
    try:
        return version("controlforge-refrain")
    except PackageNotFoundError:
        return "development"


def _wrap_to_width(text: str, font: ImageFont.FreeTypeFont, width: int) -> tuple[str, ...]:
    lines: list[str] = []
    line = ""
    for word in text.split():
        if line and font.getlength(f"{line} {word}") <= width:
            line = f"{line} {word}"
            continue
        if line:
            lines.append(line)
            line = ""
        remaining = word
        while remaining and font.getlength(remaining) > width:
            split = max(
                (index for index in range(1, len(remaining) + 1) if font.getlength(remaining[:index]) <= width),
                default=1,
            )
            lines.append(remaining[:split])
            remaining = remaining[split:]
        line = remaining
    if line:
        lines.append(line)
    return tuple(lines)


def _draw_fitted_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font_data: bytes,
    bounds: tuple[int, int, int, int],
    *,
    preferred_size: int,
    fill: str,
    right_align: bool = False,
) -> tuple[int, tuple[str, ...]]:
    left, top, right, bottom = bounds
    width, height = right - left, bottom - top
    for size in range(preferred_size, _MIN_SUPPORTING_FONT_SIZE - 1, -1):
        font = ImageFont.truetype(io.BytesIO(font_data), size=size)
        lines = _wrap_to_width(text, font, width)
        line_height = max(font.getbbox(line)[3] - font.getbbox(line)[1] for line in lines)
        spacing = max(2, size // 5)
        if (
            all(font.getlength(line) <= width for line in lines)
            and len(lines) * line_height + (len(lines) - 1) * spacing <= height
        ):
            if right_align:
                y = top
                for line in lines:
                    draw.text((right, y), line, font=font, fill=fill, anchor="rt")
                    y += line_height + spacing
            else:
                draw.multiline_text((left, top), "\n".join(lines), font=font, fill=fill, spacing=spacing)
            return size, lines
    raise ValueError(f"information text does not fit its allocated region: {text!r}")


def _information_layers(
    configuration: ApplicationConfiguration, supporting_font: ResolvedFont, stack: ExitStack
) -> tuple[InternalGraphicalLayer, ...]:
    images = [stack.enter_context(Image.new("RGBA", _LAYER_SIZE)) for _ in range(4)]
    upper_left, upper_right, lower_left, lower_right = images
    left = _REGION_MARGIN
    right = _LAYER_SIZE[0] - _REGION_MARGIN

    def logo(image: Image.Image, filename: str, position: tuple[int, int], *, align_right: bool = False) -> bool:
        asset = _read_logo(filename)
        if asset is None:
            return False
        with asset:
            asset.thumbnail((600, 100), Image.Resampling.LANCZOS)
            x, y = position
            image.paste(asset, (x - asset.width if align_right else x, y))
        return True

    def text(image: Image.Image, value: str, top: int, height: int, size: int, *, align_right: bool = False) -> None:
        _draw_fitted_text(
            ImageDraw.Draw(image),
            value,
            supporting_font.data,
            (left, top, right, top + height),
            preferred_size=size,
            fill=_MUTED,
            right_align=align_right,
        )

    if not logo(upper_left, "refrain-logo.png", (left, 64)):
        text(upper_left, "Refrain", 64, 100, 72)
    text(upper_left, "Made for a quieter kind of noticing.", 180, 64, 52)
    runtime, build = _runtime_information()
    version_text = f"Version {_application_version()}"
    if build:
        version_text += f" · build {build}"
    text(upper_left, version_text, 250, 90, 50)

    marker_font = ImageFont.truetype(io.BytesIO(supporting_font.data), size=42)
    ImageDraw.Draw(upper_right).text((right, 64), "1672", font=marker_font, fill="#AEB6B0", anchor="rt")

    text(lower_left, "RUNNING ON", 64, 55, 42)
    if runtime:
        text(lower_left, runtime, 120, 80, 52)
    text(lower_left, "DISPLAY BACKENDS", 220, 55, 42)
    backend_names = ", ".join(backend.type.upper() for backend in configuration.display_backends)
    if backend_names:
        text(lower_left, backend_names, 275, 80, 52)

    if not logo(lower_right, "controlforge-logo.png", (right, 98), align_right=True):
        text(lower_right, "ControlForge", 98, 90, 64, align_right=True)
    text(lower_right, "github.com/ControlForgeHQ/refrain", 220, 65, 50, align_right=True)
    text(lower_right, "© 2026 Edward Wright", 290, 65, 50, align_right=True)

    anchors = (("left", "top"), ("right", "top"), ("left", "bottom"), ("right", "bottom"))
    return tuple(
        InternalGraphicalLayer(image, "anchor", scale="none", anchor=LayerAnchor(horizontal, vertical))
        for image, (horizontal, vertical) in zip(images, anchors, strict=True)
    )


def prepare_information_view(
    configuration: ApplicationConfiguration,
    output_specifications: Sequence[ResolvedOutputSpecification],
) -> Mapping[ResolvedOutputSpecification, tuple[Image.Image, ...]]:
    """Prepare information-view variants for all configured output specifications."""
    if not output_specifications or any(
        not isinstance(specification, ResolvedOutputSpecification) for specification in output_specifications
    ):
        raise InformationViewPreparationError("output_specifications must be a nonempty sequence of resolved values")
    if not isinstance(configuration, ApplicationConfiguration):
        raise InformationViewPreparationError("configuration must be an ApplicationConfiguration")
    images: dict[ResolvedOutputSpecification, tuple[Image.Image, ...]] = {}
    try:
        with ExitStack() as stack:
            quotation_font = _read_font("lora")
            supporting_font = _read_font("source-sans-3")
            layers = _information_layers(configuration, supporting_font, stack)
            for specification in sorted(
                set(output_specifications),
                key=lambda item: (item.aspect_ratio, item.requested_output_size),
            ):
                image = prepare_internal_presentation(
                    LiteraryComposition(quotation=_QUOTATION, attribution=_ATTRIBUTION),
                    CompositionVisibility(quotation=True, attribution=True),
                    specification,
                    quotation_font=quotation_font,
                    source_font=quotation_font,
                    attribution_font=quotation_font,
                    background_color=_PAPER,
                    text_color=(0, 0, 0),
                    layers=layers,
                    insets=_INSETS,
                    min_font_size=84,
                    max_font_size=136,
                    presentation_style="centered",
                )
                images[specification] = (image,)
    except Exception as error:
        for stages in images.values():
            for image in stages:
                image.close()
        raise InformationViewPreparationError(f"cannot prepare information view: {error}") from error
    return MappingProxyType(images)


def prepare_no_eligible_fallback(
    configuration: ApplicationConfiguration,
    output_specifications: Sequence[ResolvedOutputSpecification | PreparedImageVariantKey],
    *,
    qr_declarations_by_variant: (
        Mapping[ResolvedOutputSpecification | PreparedImageVariantKey, Mapping[str, object] | None] | None
    ) = None,
    on_variant_error: (
        Callable[[ResolvedOutputSpecification | PreparedImageVariantKey, DailyImagePreparationError], None] | None
    ) = None,
    canonical_cache: dict[str, object] | None = None,
) -> Mapping[ResolvedOutputSpecification | PreparedImageVariantKey, tuple[Image.Image, ...]]:
    """Prepare fully revealed literary fallback images without creating a selection or cache."""
    return _prepare_uncommitted_literary_images(
        LiteraryComposition(quotation=_QUOTATION, attribution=_ATTRIBUTION),
        configuration,
        output_specifications,
        qr_declarations_by_variant=qr_declarations_by_variant,
        on_variant_error=on_variant_error,
        canonical_cache=canonical_cache,
    )


__all__ = ["InformationViewPreparationError", "prepare_information_view", "prepare_no_eligible_fallback"]
