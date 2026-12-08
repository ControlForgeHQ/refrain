from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from PIL import Image

from refrain import assets, preparation
from refrain.geometry import PresentationInsets, ResolvedOutputSpecification, resolve_presentation_geometry


def _package(path: Path, source_layers: list[dict[str, object]], **extra: object) -> Path:
    manifest = path / "custom-name.yaml"
    manifest.write_text(
        yaml.safe_dump({"format": 1, "id": "paper", "layers": source_layers, **extra}, sort_keys=False),
        encoding="utf-8",
    )
    return manifest


def test_loads_explicit_manifest_without_discovery_and_ignores_invalid_preferences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with Image.new("RGB", (4, 4), "red") as image:
        image.save(tmp_path / "image.png")
    manifest = _package(
        tmp_path,
        [{"image": "image.png"}],
        text_color=["valid", "@custom", "bad value", 4, "valid", "#abcdef", "none", "@bad value"],
        decoration_color=None,
    )

    def no_discovery(*args: object, **kwargs: object) -> None:
        pytest.fail("explicit loading must not discover assets")

    monkeypatch.setattr(assets, "discover_backgrounds", no_discovery)
    resource = assets.load_background_manifest(manifest)

    assert resource.identifier == "paper"
    assert resource.manifest == manifest
    assert resource.text_color == ("valid", "@custom")
    assert resource.decoration_color is None
    assert ".text_color[2]" in caplog.text
    assert ".text_color[3]" in caplog.text
    assert ".text_color[5]" in caplog.text
    assert ".text_color[6]" in caplog.text
    assert ".text_color[7]" in caplog.text
    assert ".decoration_color" in caplog.text


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"format": True}, ".format"),
        ({"id": "none"}, ".id"),
        ({"layers": []}, ".layers"),
        ({"layers": [{"image": "../outside.png"}]}, ".layers[0].image"),
        ({"layers": [{"image": "image.png", "opacity": True}]}, ".layers[0].opacity"),
        ({"layers": [{"image": "image.png", "method": "anchor"}]}, ".layers[0].scale"),
        ({"layers": [{"image": "image.png", "method": "nine-slice", "slices": {"left": 9}}]}, ".slices"),
    ],
)
def test_invalid_manifest_is_actionable(tmp_path: Path, changes: dict[str, object], field: str) -> None:
    with Image.new("RGB", (4, 4)) as image:
        image.save(tmp_path / "image.png")
    manifest = _package(tmp_path, [{"image": "image.png"}], **changes)
    with pytest.raises(ValueError) as error:
        assets.load_background_manifest(manifest)
    assert str(manifest) in str(error.value)
    assert field in str(error.value)


def test_invalid_yaml_and_image_are_rejected(tmp_path: Path) -> None:
    manifest = tmp_path / "background.yaml"
    manifest.write_text("format: [", encoding="utf-8")
    with pytest.raises(ValueError, match="background manifest"):
        assets.load_background_manifest(manifest)
    (tmp_path / "image.png").write_bytes(b"not an image")
    manifest = _package(tmp_path, [{"image": "image.png"}])
    with pytest.raises(ValueError, match=r"layers\[0\]\.image"):
        assets.load_background_manifest(manifest)


def test_background_only_composition_uses_shared_geometry(tmp_path: Path) -> None:
    with Image.new("RGBA", (4, 4), (255, 0, 0, 128)) as image:
        image.save(tmp_path / "red.png")
    with Image.new("RGBA", (4, 4), (0, 0, 255, 128)) as image:
        image.save(tmp_path / "blue.png")
    manifest = _package(tmp_path, [{"image": "red.png"}, {"image": "blue.png", "opacity": 50}])
    resource = assets.load_background_manifest(manifest)
    specification = ResolvedOutputSpecification("4:3", (101, 80))
    geometry = resolve_presentation_geometry(specification, PresentationInsets(0, 0, 0, 0))

    with Image.new("RGB", geometry.design_canvas_size, "white") as expected:
        for layer in resource.layers:
            with preparation.load_composition_layer_image(layer) as source:
                preparation._compose_layer(expected, source, layer)
        with expected.resize(geometry.presentation_canvas_size, Image.Resampling.LANCZOS) as intermediate:
            with intermediate.resize(geometry.requested_output_size, Image.Resampling.LANCZOS) as final:
                with preparation.render_background_file(resource, specification) as actual:
                    assert actual.mode == "RGB"
                    assert actual.size == (101, 80)
                    assert actual.tobytes() == final.tobytes()
                    assert actual.getpixel((50, 40)) != (255, 255, 255)


def test_missing_image_after_validation_fails_without_fallback(tmp_path: Path) -> None:
    image_path = tmp_path / "image.png"
    with Image.new("RGB", (4, 4), "red") as image:
        image.save(image_path)
    resource = assets.load_background_manifest(_package(tmp_path, [{"image": "image.png"}]))
    image_path.unlink()
    with pytest.raises(preparation.DailyImagePreparationError, match="layer 1"):
        preparation.render_background_file(resource, ResolvedOutputSpecification("4:3", (40, 30)))


def test_canvas_dependent_transformation_failure_is_strict(tmp_path: Path) -> None:
    with Image.new("RGB", (3201, 2), "red") as image:
        image.save(tmp_path / "wide.png")
    manifest = _package(
        tmp_path,
        [
            {
                "image": "wide.png",
                "method": "nine-slice",
                "slices": {"left": 1601, "right": 1600, "top": 0, "bottom": 0},
            }
        ],
    )
    resource = assets.load_background_manifest(manifest)
    with pytest.raises(preparation.DailyImagePreparationError, match="layer 1"):
        preparation.render_background_file(resource, ResolvedOutputSpecification("4:3", (40, 30)))
