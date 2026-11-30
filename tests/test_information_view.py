from __future__ import annotations

from dataclasses import replace
from datetime import time
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageDraw, ImageFont

import refrain.information_view as information_view
from refrain import (
    ApplicationConfiguration,
    DisplayBackendConfiguration,
    DisplayOutputConfiguration,
    PresentationInsets,
    ResolvedOutputSpecification,
    RevealSchedule,
)
from refrain.config import DestinationPresentation
from refrain.geometry import resolve_presentation_geometry


@pytest.fixture
def configuration(tmp_path: Path) -> ApplicationConfiguration:
    return ApplicationConfiguration(
        file=tmp_path / "config.yaml",
        display_backends=(
            DisplayBackendConfiguration(
                "window",
                outputs=(
                    DisplayOutputConfiguration(
                        "window", ResolvedOutputSpecification("16:9", (1920, 1080)), audience="internal"
                    ),
                ),
            ),
        ),
        day_start=time(7),
        content_directory=tmp_path / "missing-content",
        reveal=RevealSchedule(time(13), time(19)),
        presentation_insets=PresentationInsets(384, 384, 324, 324),
        fonts={},
        default_fonts=(),
        min_font_size=28,
        max_font_size=100,
    )


def prepare_default_information_image(configuration):
    specification = configuration.required_output_specifications[0]
    return information_view.prepare_information_view(configuration, (specification,))[specification][0]


def test_prepares_complete_application_owned_image_without_user_content(configuration, monkeypatch) -> None:
    compositions = []
    fitted_text = []
    direct_text = []

    original_prepare = information_view.prepare_internal_presentation
    original_draw_fitted = information_view._draw_fitted_text
    original_draw_text = ImageDraw.ImageDraw.text

    def capture_composition(composition, *args, **kwargs):
        compositions.append(composition)
        return original_prepare(composition, *args, **kwargs)

    def capture_fitted_text(draw, text, font_data, bounds, **kwargs):
        result = original_draw_fitted(draw, text, font_data, bounds, **kwargs)
        fitted_text.append(text)
        return result

    def capture_direct_text(draw, position, text, *args, **kwargs):
        direct_text.append(text)
        return original_draw_text(draw, position, text, *args, **kwargs)

    monkeypatch.setattr(information_view, "prepare_internal_presentation", capture_composition)
    monkeypatch.setattr(information_view, "_draw_fitted_text", capture_fitted_text)
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture_direct_text)

    specification = ResolvedOutputSpecification("16:9", (1920, 1080))
    image = information_view.prepare_information_view(configuration, (specification,))[specification][0]
    try:
        assert image.mode == "RGB"
        assert image.size == specification.requested_output_size
        assert image.getpixel((0, 0)) == (255, 255, 255)

        with Image.new("RGB", image.size, image.getpixel((0, 0))) as blank:
            assert ImageChops.difference(image, blank).getbbox()

        assert len(compositions) == 1
        assert compositions[0].quotation == information_view._QUOTATION
        assert compositions[0].attribution == ("Forge, Refrain Development Team")

        assert not configuration.content_directory.exists()

        assert "Made for a quieter kind of noticing." in fitted_text
        assert any(text.startswith("Version ") for text in fitted_text)
        assert "github.com/ControlForgeHQ/refrain" in fitted_text
        assert "© 2026 Edward Wright" in fitted_text

        assert "RUNNING ON" in fitted_text
        assert "DISPLAY BACKENDS" in fitted_text
        assert "NETWORK" not in fitted_text

        assert "1672" in direct_text

        for filename in (
            "refrain-logo.png",
            "controlforge-logo.png",
        ):
            logo = information_view._read_logo(filename)
            assert logo is not None
            try:
                assert logo.mode == "RGBA"
                assert logo.getbbox() is not None
            finally:
                logo.close()

    finally:
        image.close()


@pytest.mark.parametrize(
    "missing_filename",
    [
        "controlforge-logo.png",
        "refrain-logo.png",
    ],
)
def test_missing_logo_does_not_prevent_information_view_rendering(
    configuration,
    monkeypatch,
    missing_filename: str,
) -> None:
    original_read_logo = information_view._read_logo

    def read_logo_with_missing_resource(filename: str):
        if filename == missing_filename:
            return None
        return original_read_logo(filename)

    monkeypatch.setattr(
        information_view,
        "_read_logo",
        read_logo_with_missing_resource,
    )

    image = prepare_default_information_image(configuration)
    try:
        assert image.mode == "RGB"
        assert image.size == configuration.required_output_specifications[0].requested_output_size
    finally:
        image.close()


def test_branding_preserves_alpha_through_composition(configuration, monkeypatch) -> None:
    color = (24, 80, 160)

    def synthetic_logo(filename: str) -> Image.Image:
        image = Image.new("RGBA", (60, 60))
        draw = ImageDraw.Draw(image)
        for index, alpha in enumerate((0, 128, 255)):
            draw.rectangle((index * 20, 0, index * 20 + 19, 59), fill=(*color, alpha))
        return image

    monkeypatch.setattr(information_view, "_read_logo", synthetic_logo)
    specification = ResolvedOutputSpecification("16:10", (3840, 2400))
    image = information_view.prepare_information_view(configuration, (specification,))[specification][0]
    try:
        for left, top in ((64, 64), (3840 - 64 - 60, 2400 - 420 + 98)):
            for index, alpha in enumerate((0, 128, 255)):
                expected = tuple((channel * alpha + 255 * (255 - alpha) + 127) // 255 for channel in color)
                assert image.getpixel((left + index * 20 + 10, top + 20)) == expected
    finally:
        image.close()


def test_omits_unavailable_optional_runtime_details(configuration, monkeypatch) -> None:
    configuration = replace(
        configuration,
        display_backends=(),
    )

    monkeypatch.setattr(
        information_view,
        "_runtime_information",
        lambda: (None, None),
    )
    monkeypatch.setattr(
        information_view,
        "_application_version",
        lambda: "0.1.0",
    )

    fitted_text = []
    original_draw_fitted = information_view._draw_fitted_text

    def capture_fitted_text(draw, text, font_data, bounds, **kwargs):
        fitted_text.append(text)
        return original_draw_fitted(draw, text, font_data, bounds, **kwargs)

    monkeypatch.setattr(
        information_view,
        "_draw_fitted_text",
        capture_fitted_text,
    )

    specification = ResolvedOutputSpecification("16:9", (1920, 1080))
    image = information_view.prepare_information_view(configuration, (specification,))[specification][0]
    try:
        assert image.mode == "RGB"
        assert image.size == specification.requested_output_size

        assert "Version 0.1.0" in fitted_text
        assert not any("build" in text for text in fitted_text)

        assert "RUNNING ON" in fitted_text
        assert "DISPLAY BACKENDS" in fitted_text

        assert not any(
            "Python " in text or "Windows" in text or "Linux" in text or "PUBLISH" in text for text in fitted_text
        )

        assert "NETWORK" not in fitted_text
    finally:
        image.close()


def test_optional_build_metadata_requires_a_bounded_release_or_commit_identifier(monkeypatch) -> None:
    monkeypatch.setattr(information_view.platform, "system", lambda: "Linux")
    monkeypatch.setattr(information_view.platform, "machine", lambda: "x86_64")
    monkeypatch.setenv("REFRAIN_BUILD", "not-a-secret-token")
    monkeypatch.delenv("REFRAIN_COMMIT", raising=False)

    assert information_view._runtime_information()[1] is None

    monkeypatch.setenv("REFRAIN_BUILD", "v0.1.0")
    assert information_view._runtime_information()[1] == "v0.1.0"
    monkeypatch.setenv("REFRAIN_COMMIT", "abcdef0123456789")
    assert information_view._runtime_information()[1] == "abcdef012345"


def test_fitted_supporting_text_wraps_long_values_without_overflow() -> None:
    font_data = ImageFont.load_default(size=20).font_bytes
    image = Image.new("RGB", (560, 140), "white")
    try:
        fitted_size, lines = information_view._draw_fitted_text(
            ImageDraw.Draw(image),
            "https://" + "a" * 250 + ".example:8080/display/current",
            font_data,
            (10, 10, 530, 130),
            preferred_size=16,
            fill="#333333",
        )
        font = ImageFont.truetype(BytesIO(font_data), size=fitted_size)
        assert len(lines) > 1
        assert all(font.getlength(line) <= 520 for line in lines)
        assert len(lines) * (font.getbbox("Ag")[3] - font.getbbox("Ag")[1]) <= 120
        with Image.new("RGB", image.size, "white") as blank:
            difference = ImageChops.difference(image, blank)
        try:
            drawn_bounds = difference.getbbox()
        finally:
            difference.close()
        assert drawn_bounds is not None
        assert 10 <= drawn_bounds[0] <= drawn_bounds[2] <= 530
        assert 10 <= drawn_bounds[1] <= drawn_bounds[3] <= 130
    finally:
        image.close()


def test_fitted_text_can_align_an_identity_block_to_its_right_edge() -> None:
    font_data = ImageFont.load_default(size=20).font_bytes
    image = Image.new("RGB", (520, 80), "white")
    try:
        information_view._draw_fitted_text(
            ImageDraw.Draw(image),
            "Short\nA considerably longer second line.",
            font_data,
            (10, 10, 500, 70),
            preferred_size=18,
            fill="#333333",
            right_align=True,
        )
        with Image.new("RGB", image.size, "white") as blank:
            difference = ImageChops.difference(image, blank)
        try:
            bounds = difference.getbbox()
        finally:
            difference.close()
        assert bounds is not None
        assert 10 <= bounds[0] < bounds[2] <= 500
        assert bounds[2] >= 496
    finally:
        image.close()


def test_information_view_prepares_the_requested_destination_variant(configuration) -> None:
    specification = ResolvedOutputSpecification("4:3", (1600, 1200))

    images = information_view.prepare_information_view(configuration, (specification,))
    image = images[specification][0]
    try:
        assert image.size == specification.requested_output_size
    finally:
        image.close()


@pytest.mark.parametrize(
    ("aspect", "size"),
    [
        ("4:3", (1600, 1200)),
        ("5:3", (800, 480)),
        ("16:9", (1920, 1080)),
        ("16:10", (1920, 1200)),
        ("4:3", (1600, 1190)),
    ],
)
def test_internal_definition_and_corner_separation(configuration, monkeypatch, aspect, size):
    specification = ResolvedOutputSpecification(aspect, size)
    original = information_view.prepare_internal_presentation
    observed = []

    def inspect(composition, visibility, output, **settings):
        assert composition.quotation == information_view._QUOTATION
        assert composition.attribution == information_view._ATTRIBUTION
        assert visibility.quotation and visibility.attribution and not visibility.source
        assert output == specification
        assert settings["background_color"] == (255, 255, 255)
        assert settings["text_color"] == (0, 0, 0)
        assert settings["quotation_font"].identifier == "lora"
        assert settings["presentation_style"] == "centered"
        geometry = resolve_presentation_geometry(output, settings["insets"])
        width, height = geometry.design_canvas_size
        literary = geometry.design_literary_bounds
        bounds = []
        for layer in settings["layers"]:
            assert layer.method == "anchor" and layer.scale == "none" and layer.tint is None
            assert layer.image.mode == "RGBA"
            x0, y0, x1, y1 = layer.image.getbbox()
            x = 0 if layer.anchor.horizontal == "left" else width - layer.image.width
            y = 0 if layer.anchor.vertical == "top" else height - layer.image.height
            bounds.append((x + x0, y + y0, x + x1, y + y1))
        assert [(layer.anchor.horizontal, layer.anchor.vertical) for layer in settings["layers"]] == [
            ("left", "top"),
            ("right", "top"),
            ("left", "bottom"),
            ("right", "bottom"),
        ]
        for index, (left, top, right, bottom) in enumerate(bounds):
            assert 0 < left < right < width and 0 < top < bottom < height
            assert bottom <= literary[1] or top >= literary[3]
            for other in bounds[index + 1 :]:
                assert right <= other[0] or other[2] <= left or bottom <= other[1] or other[3] <= top
        observed.append(bounds)
        return original(composition, visibility, output, **settings)

    monkeypatch.setattr(information_view, "prepare_internal_presentation", inspect)
    image = information_view.prepare_information_view(configuration, (specification,))[specification][0]
    try:
        assert image.size == size
        assert len(observed) == 1
    finally:
        image.close()


def test_information_view_ignores_artistic_configuration_and_destination_overrides(configuration, monkeypatch):
    monkeypatch.setattr(information_view, "_runtime_information", lambda: ("Test platform · Python 3", None))
    specification = configuration.required_output_specifications[0]
    output = configuration.display_backends[0].outputs[0]
    modified = replace(
        configuration,
        presentation_insets=PresentationInsets(10, 20, 30, 40),
        min_font_size=5,
        max_font_size=10,
        default_fonts=("unavailable",),
        default_backgrounds=("unavailable",),
        display_backends=(
            replace(
                configuration.display_backends[0],
                outputs=(replace(output, presentation=DestinationPresentation(font="other", qr_enabled=True)),),
            ),
        ),
    )
    first = prepare_default_information_image(configuration)
    second = information_view.prepare_information_view(modified, (specification,))[specification][0]
    try:
        with ImageChops.difference(first, second) as difference:
            assert difference.getbbox() is None
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize("font_name", ["lora", "source-sans-3"])
def test_required_font_failure_is_reported(configuration, monkeypatch, font_name):
    original = information_view._read_font

    def missing_font(name):
        if name == font_name:
            raise OSError("font unavailable")
        return original(name)

    monkeypatch.setattr(information_view, "_read_font", missing_font)
    with pytest.raises(information_view.InformationViewPreparationError, match="font unavailable"):
        prepare_default_information_image(configuration)


def test_required_layer_failure_is_reported(configuration, monkeypatch):
    original = information_view._information_layers

    def invalid_layer(configuration, font, stack):
        layers = original(configuration, font, stack)
        return (replace(layers[0], scale="invalid"), *layers[1:])

    monkeypatch.setattr(information_view, "_information_layers", invalid_layer)
    with pytest.raises(information_view.InformationViewPreparationError, match="graphical layer 0"):
        prepare_default_information_image(configuration)


def test_failure_closes_previous_variants(configuration, monkeypatch):
    original = information_view.prepare_internal_presentation
    prepared = []

    def fail_second(*args, **kwargs):
        if prepared:
            raise ValueError("second output failed")
        image = original(*args, **kwargs)
        prepared.append(image)
        return image

    monkeypatch.setattr(information_view, "prepare_internal_presentation", fail_second)
    with pytest.raises(information_view.InformationViewPreparationError, match="second output failed"):
        information_view.prepare_information_view(
            configuration,
            (ResolvedOutputSpecification("16:9", (800, 450)), ResolvedOutputSpecification("4:3", (800, 600))),
        )
    with pytest.raises(ValueError, match="closed"):
        prepared[0].getpixel((0, 0))


def test_information_view_does_not_expose_environment_or_change_state(configuration, tmp_path, monkeypatch):
    monkeypatch.setenv("REFRAIN_BUILD", "private-configuration-secret")
    monkeypatch.setenv("REFRAIN_COMMIT", "private-credential")
    monkeypatch.setenv("OTHER_SECRET", "private-token")
    seen = []
    original = information_view._draw_fitted_text

    def capture(draw, text, *args, **kwargs):
        seen.append(text)
        return original(draw, text, *args, **kwargs)

    monkeypatch.setattr(information_view, "_draw_fitted_text", capture)
    state = tmp_path / "state.json"
    checkpoint = tmp_path / "publication.json"
    state.write_bytes(b"existing state")
    checkpoint.write_bytes(b"existing checkpoint")
    image = prepare_default_information_image(configuration)
    image.close()
    assert all("private-" not in text for text in seen)
    assert state.read_bytes() == b"existing state"
    assert checkpoint.read_bytes() == b"existing checkpoint"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["publication.json", "state.json"]
