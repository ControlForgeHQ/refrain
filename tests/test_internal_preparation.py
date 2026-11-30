from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from PIL import Image, ImageChops, ImageFont

import refrain.preparation as preparation
from refrain.config import DestinationPresentation, DisplayOutputConfiguration, LayerAnchor, NineSliceParameters
from refrain.geometry import PresentationInsets, ResolvedOutputSpecification
from refrain.persistence import ResolvedFont
from refrain.preparation import DailyImagePreparationError, InternalGraphicalLayer, prepare_internal_presentation
from refrain.renderer import CompositionVisibility, LiteraryComposition


@pytest.fixture
def inputs():
    font = ResolvedFont("application-font", ImageFont.load_default(size=20).font_bytes)
    return {
        "composition": LiteraryComposition("A supplied quotation", "A source", "An author"),
        "visibility": CompositionVisibility(True, True, True),
        "output_specification": ResolvedOutputSpecification("4:3", (640, 480)),
        "quotation_font": font,
        "source_font": font,
        "attribution_font": font,
        "background_color": (240, 241, 242),
        "text_color": (15, 20, 25),
        "layers": (),
        "insets": PresentationInsets(400, 400, 400, 400),
        "min_font_size": 80,
        "max_font_size": 180,
        "presentation_style": "centered",
    }


@pytest.mark.parametrize(
    ("aspect", "size"),
    [("4:3", (640, 480)), ("5:3", (600, 360)), ("16:9", (640, 360)), ("16:10", (640, 390))],
)
def test_internal_output_uses_supplied_layers_and_requested_geometry(inputs, aspect, size):
    with Image.new("RGBA", (400, 300), (250, 0, 0, 255)) as artwork:
        inputs["layers"] = (
            InternalGraphicalLayer(artwork, "anchor", scale="none", anchor=LayerAnchor("right", "bottom")),
        )
        inputs["output_specification"] = ResolvedOutputSpecification(aspect, size)
        with prepare_internal_presentation(**inputs) as result:
            assert result.size == size
            assert result.mode == "RGB"
            assert result.getpixel((size[0] - 3, size[1] - 3)) == (250, 0, 0)
            assert result.getpixel((2, 2)) == inputs["background_color"]
            assert result.getbbox() is not None
        assert artwork.getpixel((0, 0)) == (250, 0, 0, 255)


def test_internal_settings_visibility_and_tint_affect_rendering(inputs):
    with Image.new("RGBA", (500, 300), (100, 120, 140, 255)) as artwork:
        inputs["layers"] = (
            InternalGraphicalLayer(
                artwork, "anchor", scale="none", anchor=LayerAnchor("left", "top"), tint=(0, 150, 0)
            ),
        )
        with prepare_internal_presentation(**inputs) as visible:
            assert visible.getpixel((3, 3)) == (0, 150, 0)
            inputs["visibility"] = CompositionVisibility(True, False, False)
            with prepare_internal_presentation(**inputs) as concealed:
                assert ImageChops.difference(visible, concealed).getbbox() is not None
        assert artwork.getpixel((0, 0)) == (100, 120, 140, 255)


@pytest.mark.parametrize("method", ["cover", "contain", "nine-slice"])
def test_internal_layers_reuse_existing_transformations(inputs, method):
    with Image.new("RGB", (100, 100), (25, 100, 175)) as artwork:
        slices = NineSliceParameters(10, 10, 10, 10) if method == "nine-slice" else None
        inputs["layers"] = (InternalGraphicalLayer(artwork, method, nine_slice=slices),)
        with prepare_internal_presentation(**inputs) as result:
            assert result.getpixel((320, 10)) == (25, 100, 175)


def test_internal_path_never_resolves_or_recovers_ordinary_resources(inputs, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("ordinary artistic selection or recovery was used")

    for name in (
        "resolve_canonical_presentation",
        "_resolve_presentation_choices",
        "_generate_daily_background",
        "_apply_daily_decoration",
        "_resolve_fonts",
    ):
        monkeypatch.setattr(preparation, name, forbidden)
    with prepare_internal_presentation(**inputs) as result:
        assert result.size == (640, 480)


def test_internal_ignores_destination_artistic_overrides(inputs):
    output = inputs["output_specification"]
    destinations = (
        DisplayOutputConfiguration(
            "first", output, DestinationPresentation(background="none", text_color=("black",)), audience="internal"
        ),
        DisplayOutputConfiguration(
            "second", output, DestinationPresentation(decoration="none", font="other-font"), audience="internal"
        ),
    )
    inputs["output_specification"] = destinations[0].output_specification
    with prepare_internal_presentation(**inputs) as first:
        inputs["output_specification"] = destinations[1].output_specification
        with prepare_internal_presentation(**inputs) as second, ImageChops.difference(first, second) as difference:
            assert difference.getbbox() is None


@pytest.mark.parametrize("failure", ["font", "closed-layer", "invalid-method", "invalid-slices"])
def test_internal_unusable_resources_fail_without_recovery(inputs, monkeypatch, failure):
    def forbidden(*args, **kwargs):
        raise AssertionError("ordinary resource recovery was used")

    monkeypatch.setattr(preparation, "_resolve_fonts", forbidden)
    monkeypatch.setattr(preparation, "_generate_daily_background", forbidden)
    artwork = Image.new("RGB", (10, 10), "red")
    try:
        if failure == "font":
            inputs["source_font"] = ResolvedFont("bad", b"not a font")
        elif failure == "closed-layer":
            artwork.close()
            inputs["layers"] = (InternalGraphicalLayer(artwork, "cover"),)
        elif failure == "invalid-method":
            inputs["layers"] = (InternalGraphicalLayer(artwork, "invalid"),)
        else:
            inputs["layers"] = (
                InternalGraphicalLayer(artwork, "nine-slice", nine_slice=NineSliceParameters(6, 6, 0, 0)),
            )
        with pytest.raises(DailyImagePreparationError, match="unusable"):
            prepare_internal_presentation(**inputs)
    finally:
        artwork.close()


@pytest.mark.parametrize(("size", "frames"), [((36_864_001, 1), 1), ((10, 10), 2)])
def test_internal_checks_source_safety_before_decoding(inputs, size, frames):
    artwork = MagicMock(spec=Image.Image)
    artwork.mode = "RGB"
    artwork.width, artwork.height = size
    artwork.n_frames = frames
    inputs["layers"] = (InternalGraphicalLayer(artwork, "cover"),)
    with pytest.raises(DailyImagePreparationError, match="dimensions or frame count"):
        prepare_internal_presentation(**inputs)
    artwork.load.assert_not_called()
    artwork.close.assert_not_called()


@pytest.mark.parametrize("method", ["cover", "anchor"])
def test_internal_rejects_oversized_transformation_before_resize(inputs, monkeypatch, method):
    with Image.new("RGB", (1, 100), "red") as artwork:

        def unexpected_resize(*args, **kwargs):
            raise AssertionError("oversized raster was allocated")

        monkeypatch.setattr(artwork, "resize", unexpected_resize)
        inputs["layers"] = (
            InternalGraphicalLayer(artwork, method, scale="horizontal", anchor=LayerAnchor("left", "top")),
        )
        with pytest.raises(DailyImagePreparationError, match="image allocation"):
            prepare_internal_presentation(**inputs)
        assert artwork.getpixel((0, 0)) == (255, 0, 0)
