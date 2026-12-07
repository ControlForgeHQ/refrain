from __future__ import annotations

import logging
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from PIL import Image, ImageFont
from resource_helpers import write_font_bundle

import refrain.preparation as preparation
from refrain import PresentationInsets, load_application_config


def _config_data(**sections: object) -> dict[str, object]:
    data: dict[str, object] = {
        "presentation": {"insets": {"left": 384, "right": 384, "top": 216, "bottom": 216}},
        "fonts": {"pools": {"default": ["test-font"]}},
        "backgrounds": {"pools": {"default": ["none"]}},
        "decorations": {"pools": {"default": ["none"]}},
        "text": {"min_font_size": 12, "max_font_size": 32},
        "destinations": [{"id": "window", "type": "window", "audience": "internal"}],
    }
    data.update(sections)
    return data


def _write_config(path: Path, data: dict[str, object] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_font_bundle(path.parent / "assets" / "fonts" / "test-font")
    path.write_text(yaml.safe_dump(data or _config_data(), sort_keys=False), encoding="utf-8")
    return path


def _write_png(path: Path, mode: str = "RGB", size: tuple[int, int] = (19, 13)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new(mode, size).save(path)
    return path


def _write_manifest(directory: Path, name: str, data: dict[str, object]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_discovers_standalone_and_packaged_backgrounds_without_changing_pool(tmp_path: Path) -> None:
    asset_root = tmp_path / "assets" / "backgrounds"
    _write_png(asset_root / "paper" / "handmade-paper.png", size=(13, 27))
    package = asset_root / "forest"
    _write_png(package / "layers" / "forest.png", size=(41, 23))
    _write_png(package / "inside.png")
    _write_manifest(
        package,
        "background.yaml",
        {"format": 1, "id": "forest", "layers": [{"image": "layers/forest.png"}]},
    )

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert {"handmade-paper", "forest"} <= set(config.backgrounds)
    assert "inside" not in config.backgrounds
    assert config.default_backgrounds == ("none",)
    assert config.backgrounds["forest"].path is None
    assert config.backgrounds["forest"].layers[0].image == package / "layers" / "forest.png"
    assert config.backgrounds["forest"].layers[0].method == "cover"


@pytest.mark.parametrize("category", ["background", "decoration"])
@pytest.mark.parametrize("opacity", [None, 0, 37, 100])
def test_layer_opacity_is_registered(tmp_path: Path, caplog, category: str, opacity: int | None) -> None:
    package = tmp_path / "assets" / f"{category}s" / "example"
    _write_png(package / "image.png")
    layer = {"image": "image.png"}
    if opacity is not None:
        layer["opacity"] = opacity
    _write_manifest(package, f"{category}.yaml", {"format": 1, "id": "example", "layers": [layer]})

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    registry = config.backgrounds if category == "background" else config.decorations
    assert registry["example"].layers[0].opacity == (100 if opacity is None else opacity)
    assert ".opacity" not in caplog.text


@pytest.mark.parametrize("category", ["background", "decoration"])
@pytest.mark.parametrize("opacity", [True, False, 0.0, 50.5, "50", None, -1, 101])
def test_invalid_layer_opacity_excludes_only_its_resource(
    tmp_path: Path, caplog, category: str, opacity: object
) -> None:
    root = tmp_path / "assets" / f"{category}s"
    for identifier, layer in (
        ("invalid", {"image": "image.png", "opacity": opacity}),
        ("valid", {"image": "image.png"}),
    ):
        package = root / identifier
        _write_png(package / "image.png")
        _write_manifest(package, f"{category}.yaml", {"format": 1, "id": identifier, "layers": [layer]})

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    registry = config.backgrounds if category == "background" else config.decorations
    assert "invalid" not in registry
    assert "valid" in registry
    assert f"{category}.yaml.layers[0].opacity" in caplog.text
    assert f"{category} excluded" in caplog.text


def test_manifest_opacity_reaches_ordered_background_and_decoration_composition(tmp_path: Path) -> None:
    for category, mode, color in (
        ("background", "RGB", (0, 0, 0)),
        ("decoration", "RGBA", (255, 0, 0, 128)),
    ):
        package = tmp_path / "assets" / f"{category}s" / "example"
        package.mkdir(parents=True)
        with Image.new(mode, (3, 3), color) as image:
            image.save(package / "image.png")
        layer = {"image": "image.png", "opacity": 50}
        if category == "decoration":
            layer["tintable"] = False
        _write_manifest(package, f"{category}.yaml", {"format": 1, "id": "example", "layers": [layer]})

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    with preparation._generate_daily_background((3, 3), "example", config.backgrounds) as background:
        assert background.getpixel((1, 1)) == (127, 127, 127)
        preparation._apply_daily_decoration(background, "example", config.decorations, (0, 0, 255))
        assert background.getpixel((1, 1)) == (159, 95, 95)


@pytest.mark.parametrize(
    ("manifest", "diagnostic"),
    [
        ({"format": 1, "id": "invalid", "image": "background.png"}, ".image"),
        ({"format": 1, "id": "invalid", "layers": []}, ".layers"),
        ({"format": 1, "id": "invalid", "layers": [None]}, ".layers[0]"),
        (
            {"format": 1, "id": "invalid", "layers": [{"image": "background.png", "method": "stretch"}]},
            ".method",
        ),
        (
            {"format": 1, "id": "invalid", "layers": [{"image": "background.png", "method": "contain", "slices": {}}]},
            ".slices",
        ),
        (
            {"format": 1, "id": "invalid", "layers": [{"image": "background.png", "method": "nine-slice"}]},
            ".slices",
        ),
        (
            {"format": 1, "id": "invalid", "layers": [{"image": "../outside.png", "method": "cover"}]},
            ".image",
        ),
    ],
)
def test_invalid_background_packages_are_excluded_independently(
    tmp_path: Path,
    caplog,
    manifest: dict[str, object],
    diagnostic: str,
) -> None:
    root = tmp_path / "assets" / "backgrounds"
    bad = root / "bad"
    good = root / "good"
    _write_png(bad / "background.png")
    _write_manifest(bad, "background.yaml", manifest)
    _write_png(good / "background.png")
    _write_manifest(
        good,
        "background.yaml",
        {"format": 1, "id": "good", "layers": [{"image": "background.png", "method": "contain"}]},
    )

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert "good" in config.backgrounds
    assert "bad" not in config.backgrounds
    assert diagnostic in caplog.text


@pytest.mark.parametrize(
    ("field", "preference", "expected"),
    [
        ("text_color", "black", ("black",)),
        ("text_color", ["black", "red"], ("black", "red")),
        ("decoration_color", "red", ("red",)),
        ("decoration_color", ["red", "black"], ("red", "black")),
    ],
)
def test_background_color_preferences_accept_scalar_and_list_forms(
    tmp_path: Path,
    field: str,
    preference: object,
    expected: tuple[str, ...],
) -> None:
    package = tmp_path / "assets" / "backgrounds" / "paper"
    _write_png(package / "paper.png")
    _write_manifest(
        package,
        "background.yaml",
        {"format": 1, "id": "paper", "layers": [{"image": "paper.png"}], field: preference},
    )

    resource = load_application_config(_write_config(tmp_path / "config.yaml")).backgrounds["paper"]

    assert getattr(resource, field) == expected


def test_invalid_background_color_preferences_are_ignored_without_excluding_package(
    tmp_path: Path,
    caplog,
) -> None:
    package = tmp_path / "assets" / "backgrounds" / "paper"
    _write_png(package / "paper.png")
    _write_manifest(
        package,
        "background.yaml",
        {
            "format": 1,
            "id": "paper",
            "layers": [{"image": "paper.png"}],
            "text_color": [],
            "decoration_color": ["red", 1],
        },
    )

    resource = load_application_config(_write_config(tmp_path / "config.yaml")).backgrounds["paper"]

    assert resource.text_color is None
    assert resource.decoration_color == ("red",)
    assert ".text_color" in caplog.text
    assert ".decoration_color[1]" in caplog.text


def test_bundled_font_manifests_register_every_usable_static_face(tmp_path: Path) -> None:
    config = load_application_config(_write_config(tmp_path / "config.yaml"))
    font_root = Path(__file__).parents[1] / "src" / "refrain" / "assets" / "fonts"

    for manifest_path in sorted(font_root.rglob("font.yaml")):
        package = manifest_path.parent
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        identifier = manifest["id"]
        expected_faces = {name: package / path for name, path in manifest["faces"].items()}
        resource = config.fonts[identifier]

        assert resource.bundled
        assert any(
            path.is_file() and ("license" in path.name.lower() or path.stem.upper() in {"OFL", "COPYING"})
            for path in package.rglob("*")
        )
        assert dict(resource.faces) == expected_faces
        assert "regular" in resource.faces
        for font_path in resource.faces.values():
            ImageFont.truetype(font_path, size=12)


def test_bundled_resources_are_discovered_and_not_added_to_default_pools(tmp_path: Path, monkeypatch) -> None:
    package_root = tmp_path / "package"
    assets = package_root / "assets"
    background = _write_png(assets / "backgrounds" / "future-paper.png")
    font_package = assets / "fonts" / "future-font"
    font_package.mkdir(parents=True)
    write_font_bundle(font_package, "future-font")
    _write_manifest(
        font_package,
        "font.yaml",
        {"format": 1, "id": "future-font", "faces": {"regular": "Regular.ttf"}},
    )
    decoration_package = assets / "decorations" / "future-frame"
    _write_png(decoration_package / "overlay.png", "RGBA")
    _write_manifest(
        decoration_package,
        "decoration.yaml",
        {"format": 1, "id": "future-frame", "layers": [{"image": "overlay.png"}]},
    )
    monkeypatch.setattr("refrain.config.files", lambda _package: package_root)
    config_path = _write_config(
        tmp_path / "config.yaml",
        _config_data(
            fonts={"pools": {"default": ["future-font"]}},
            backgrounds={"pools": {"default": ["none"]}},
            decorations={"pools": {"default": ["none"]}},
        ),
    )

    config = load_application_config(config_path)

    assert config.fonts["future-font"].bundled
    assert config.default_fonts == ("future-font",)
    assert config.backgrounds["future-paper"].bundled
    assert config.default_backgrounds == ("none",)
    assert config.decorations["future-frame"].bundled
    assert config.default_decorations == ("none",)

    background.unlink()
    shutil.rmtree(font_package)
    shutil.rmtree(decoration_package)
    reloaded = load_application_config(config_path)
    assert "future-paper" not in reloaded.backgrounds
    assert "future-font" not in reloaded.fonts
    assert "future-frame" not in reloaded.decorations
    assert reloaded.default_backgrounds == ("none",)


def test_invalid_bundled_identity_blocks_custom_substitution(tmp_path: Path) -> None:
    bundled_root = tmp_path / "package" / "assets" / "backgrounds"
    _write_manifest(
        bundled_root / "broken",
        "background.yaml",
        {"format": 1, "id": "claimed-paper", "layers": [{"image": "missing.png"}]},
    )
    custom_root = tmp_path / "user-assets" / "backgrounds"
    _write_png(custom_root / "claimed-paper.png")
    diagnostics: list[str] = []

    def report(_field: str, message: str, _severity: int) -> None:
        diagnostics.append(message)

    from refrain.assets import discover_backgrounds

    registry = discover_backgrounds(bundled_root, custom_root, report)

    assert "claimed-paper" not in registry
    assert any("conflicts with bundled identifier 'claimed-paper'" in message for message in diagnostics)
    assert any("is invalid; background excluded" in message for message in diagnostics)


def test_duplicate_bundled_backgrounds_are_all_excluded(tmp_path: Path) -> None:
    bundled_root = tmp_path / "package" / "assets" / "backgrounds"
    _write_png(bundled_root / "a" / "shared-paper.png")
    _write_png(bundled_root / "b" / "shared-paper.png")
    diagnostics: list[str] = []

    def report(_field: str, message: str, _severity: int) -> None:
        diagnostics.append(message)

    from refrain.assets import discover_backgrounds

    registry = discover_backgrounds(bundled_root, tmp_path / "user-assets" / "backgrounds", report)

    assert "shared-paper" not in registry
    assert diagnostics == [
        f"bundled assets at {bundled_root / 'a' / 'shared-paper.png'}, "
        f"{bundled_root / 'b' / 'shared-paper.png'} share identifier 'shared-paper'; all are excluded"
    ]


def _write_resource(root: Path, category: str, location: str, identifier: str, *, valid: bool = True) -> Path:
    package = root / location
    if category == "fonts":
        write_font_bundle(package, identifier)
        manifest = {"format": 1, "id": identifier, "faces": {"regular": "Regular.ttf" if valid else "missing.ttf"}}
        name = "font.yaml"
    else:
        _write_png(package / "image.png")
        manifest = {"format": 1, "id": identifier, "layers": [{"image": "image.png" if valid else "missing.png"}]}
        name = "background.yaml" if category == "backgrounds" else "decoration.yaml"
    return _write_manifest(package, name, manifest)


def _discover_resources(category: str, bundled: Path, custom: Path, diagnostics: list[tuple[str, str]]) -> dict:
    from refrain.assets import discover_backgrounds, discover_decorations, discover_fonts

    def report(field: str, message: str, _severity: int) -> None:
        diagnostics.append((field, message))

    if category == "fonts":
        return discover_fonts(bundled, custom, report)
    if category == "backgrounds":
        return discover_backgrounds(bundled, custom, report)
    return discover_decorations(bundled, custom, set(), set(), report, lambda *_args: None)


@pytest.mark.parametrize("category", ["fonts", "backgrounds", "decorations"])
@pytest.mark.parametrize("second_valid", [True, False])
def test_bundled_claim_collisions_exclude_all_and_block_custom(
    tmp_path: Path, monkeypatch, category: str, second_valid: bool
) -> None:
    import refrain.assets as assets

    bundled = tmp_path / "bundled" / category
    custom = tmp_path / "custom" / category
    first = _write_resource(bundled, category, "z-first", "shared")
    second = _write_resource(bundled, category, "a-second", "shared", valid=second_valid)
    _write_resource(bundled, category, "unique", "unique")
    _write_resource(custom, category, "replacement", "shared")
    diagnostics: list[tuple[str, str]] = []

    registry = _discover_resources(category, bundled, custom, diagnostics)

    assert "shared" not in registry
    assert registry["unique"].bundled
    collisions = [message for _, message in diagnostics if "bundled assets at" in message]
    assert collisions == [f"bundled assets at {second}, {first} share identifier 'shared'; all are excluded"]
    assert any("conflicts with bundled identifier 'shared'" in message for _, message in diagnostics)

    original_children = assets._children
    monkeypatch.setattr(assets, "_children", lambda *args: list(reversed(original_children(*args))))
    reversed_diagnostics: list[tuple[str, str]] = []
    reversed_registry = _discover_resources(category, bundled, custom, reversed_diagnostics)
    assert set(registry) == set(reversed_registry)
    assert [message for _, message in reversed_diagnostics if "bundled assets at" in message] == collisions


@pytest.mark.parametrize("category", ["fonts", "backgrounds", "decorations"])
def test_custom_collisions_only_include_valid_candidates(tmp_path: Path, category: str) -> None:
    bundled = tmp_path / "bundled" / category
    custom = tmp_path / "custom" / category
    _write_resource(bundled, category, "broken", "reserved", valid=False)
    _write_resource(custom, category, "blocked", "reserved")
    _write_resource(custom, category, "bad", "usable", valid=False)
    _write_resource(custom, category, "good", "usable")
    first = _write_resource(custom, category, "first", "duplicate")
    second = _write_resource(custom, category, "second", "duplicate")
    _write_resource(custom, category, "invalid", "duplicate", valid=False)
    diagnostics: list[tuple[str, str]] = []

    registry = _discover_resources(category, bundled, custom, diagnostics)

    assert "reserved" not in registry
    assert "duplicate" not in registry
    assert not registry["usable"].bundled
    collisions = [message for _, message in diagnostics if "custom assets at" in message]
    assert collisions == [f"custom assets at {first}, {second} share identifier 'duplicate'; all are excluded"]


def test_bundled_packaged_and_standalone_background_claims_collide(tmp_path: Path) -> None:
    bundled = tmp_path / "bundled"
    package = _write_resource(bundled, "backgrounds", "package", "shared")
    standalone = _write_png(bundled / "shared.png")
    diagnostics: list[tuple[str, str]] = []

    registry = _discover_resources("backgrounds", bundled, tmp_path / "custom", diagnostics)

    assert "shared" not in registry
    assert [message for _, message in diagnostics if "bundled assets at" in message] == [
        f"bundled assets at {package}, {standalone} share identifier 'shared'; all are excluded"
    ]


def test_resource_identifiers_are_category_scoped(tmp_path: Path) -> None:
    for category in ("fonts", "backgrounds", "decorations"):
        bundled = tmp_path / "bundled" / category
        _write_resource(bundled, category, "one", "shared")
        if category == "fonts":
            _write_resource(bundled, category, "two", "shared")
        registry = _discover_resources(category, bundled, tmp_path / "custom" / category, [])
        assert ("shared" in registry) is (category != "fonts")


@pytest.mark.parametrize("category", ["fonts", "backgrounds", "decorations"])
def test_unreadable_or_invalid_manifest_identity_does_not_claim_identifier(tmp_path: Path, category: str) -> None:
    bundled = tmp_path / "bundled" / category
    custom = tmp_path / "custom" / category
    malformed = _write_resource(bundled, category, "malformed", "shared")
    malformed.write_text("id: [", encoding="utf-8")
    _write_resource(bundled, category, "invalid-id", "invalid id")
    _write_resource(custom, category, "valid", "shared")
    diagnostics: list[tuple[str, str]] = []

    registry = _discover_resources(category, bundled, custom, diagnostics)

    assert not registry["shared"].bundled
    assert not any("bundled assets at" in message for _, message in diagnostics)


def test_invalid_bundled_standalone_background_still_claims_identifier(tmp_path: Path) -> None:
    bundled = tmp_path / "bundled"
    standalone = bundled / "shared.png"
    standalone.parent.mkdir()
    standalone.write_bytes(b"not a PNG")
    package = _write_resource(bundled, "backgrounds", "package", "shared")
    diagnostics: list[tuple[str, str]] = []

    registry = _discover_resources("backgrounds", bundled, tmp_path / "custom", diagnostics)

    assert "shared" not in registry
    assert [message for _, message in diagnostics if "bundled assets at" in message] == [
        f"bundled assets at {package}, {standalone} share identifier 'shared'; all are excluded"
    ]


def test_none_remains_reserved_for_visual_resource_registries(tmp_path: Path, caplog) -> None:
    root = tmp_path / "assets"
    _write_png(root / "backgrounds" / "none.png")
    font_package = root / "fonts" / "none"
    font_package.mkdir(parents=True)
    write_font_bundle(font_package, "none")
    _write_manifest(font_package, "font.yaml", {"format": 1, "id": "none", "faces": {"regular": "Regular.ttf"}})
    decoration_package = root / "decorations" / "none"
    _write_png(decoration_package / "overlay.png", "RGBA")
    _write_manifest(
        decoration_package,
        "decoration.yaml",
        {"format": 1, "id": "none", "layers": [{"image": "overlay.png"}]},
    )

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert "none" not in config.backgrounds
    assert "none" not in config.fonts
    assert "none" not in config.decorations
    assert "reserved identifier 'none' cannot be registered" in caplog.text


def test_image_discovery_checks_metadata_without_decoding_or_copying(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "assets"
    _write_png(root / "backgrounds" / "paper.png")
    _write_png(root / "decorations" / "border" / "border.png", "RGBA")
    _write_manifest(
        root / "decorations" / "border",
        "decoration.yaml",
        {"format": 1, "id": "border", "layers": [{"image": "border.png", "method": "contain"}]},
    )

    def reject_decode_or_copy(*args, **kwargs):
        raise AssertionError("discovery must not decode or copy source image pixels")

    monkeypatch.setattr(Image.Image, "load", reject_decode_or_copy)
    monkeypatch.setattr(Image.Image, "copy", reject_decode_or_copy)

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert "paper" in config.backgrounds
    assert "border" in config.decorations


def test_image_loaders_do_not_copy_decoded_source_images(tmp_path: Path, monkeypatch) -> None:
    from refrain.config import (
        BackgroundResource,
        DecorationLayerResource,
        load_background_image,
        load_decoration_layer_image,
    )

    background_path = _write_png(tmp_path / "paper.png")
    decoration_path = _write_png(tmp_path / "border.png", "RGBA")

    def reject_copy(*args, **kwargs):
        raise AssertionError("image loading must not copy the full-resolution source")

    monkeypatch.setattr(Image.Image, "copy", reject_copy)

    with load_background_image(BackgroundResource("paper", background_path, False)) as image:
        assert image.size == (19, 13)
        assert image.mode == "RGB"
    with load_decoration_layer_image(DecorationLayerResource(decoration_path, "contain")) as image:
        assert image.size == (19, 13)
        assert image.mode == "RGBA"


def test_discovers_font_bundles_and_decoration_metadata(tmp_path: Path, caplog) -> None:
    font_dir = tmp_path / "assets" / "fonts" / "literary"
    font_dir.mkdir(parents=True)
    regular = write_font_bundle(font_dir, "literary")
    (font_dir / "Script.otf").write_bytes(regular.read_bytes())
    _write_manifest(
        font_dir,
        "font.yaml",
        {
            "format": 1,
            "id": "literary",
            "faces": {"regular": "Regular.ttf", "handwritten": "Script.otf"},
            "font_faces": {"quotation": "handwritten", "attribution": "italic"},
        },
    )
    decoration_dir = tmp_path / "assets" / "decorations" / "botanical"
    _write_png(decoration_dir / "border.png", "RGBA")
    _write_manifest(
        decoration_dir,
        "decoration.yaml",
        {
            "format": 1,
            "id": "botanical-border",
            "layers": [{"image": "border.png", "method": "contain"}],
            "presentation_insets": {"left": 461, "right": 461, "top": 346, "bottom": 346},
            "font": "missing-font",
            "background": "missing-background",
            "font_faces": {"source": "handwritten"},
        },
    )

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert set(config.fonts["literary"].faces) == {"regular", "handwritten"}
    assert dict(config.fonts["literary"].font_faces) == {"quotation": "handwritten", "attribution": "italic"}
    assert config.fonts["literary"].path == font_dir / "Regular.ttf"
    decoration = config.decorations["botanical-border"]
    assert decoration.presentation_insets == PresentationInsets(461, 461, 346, 346)
    assert decoration.font is None
    assert decoration.background is None
    assert dict(decoration.font_faces) == {"source": "handwritten"}
    assert decoration.tintable is True
    assert decoration.decoration_color is None
    assert config.default_fonts == ("test-font",)
    assert config.default_decorations == ("none",)
    assert "font preference 'missing-font' is unavailable" in caplog.text
    assert "background preference 'missing-background' is unavailable" in caplog.text


@pytest.mark.parametrize(
    ("tintable", "include_tintable", "color", "expected_tintable", "expected_color"),
    [
        (True, True, ["sage-green", "burnt-orange"], True, ("sage-green", "burnt-orange")),
        (False, True, "red", False, ("red",)),
        ("true", True, ["sage-green"], True, ("sage-green",)),
        (1, True, ["sage-green", 1], True, ("sage-green",)),
        (None, False, [], True, None),
        (None, True, None, True, None),
    ],
)
def test_decoration_tintability_and_color_preference_are_optional(
    tmp_path: Path,
    caplog,
    tintable: object,
    include_tintable: bool,
    color: object,
    expected_tintable: bool,
    expected_color: tuple[str, ...] | None,
) -> None:
    package = tmp_path / "assets" / "decorations" / "border"
    _write_png(package / "border.png", "RGBA")
    manifest: dict[str, object] = {
        "format": 1,
        "id": "border",
        "layers": [{"image": "border.png", "method": "contain"}],
        "decoration_color": color,
    }
    if include_tintable:
        manifest["tintable"] = tintable
    _write_manifest(package, "decoration.yaml", manifest)

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    decoration = config.decorations["border"]
    assert decoration.tintable is expected_tintable
    assert decoration.decoration_color == expected_color
    if include_tintable and type(tintable) is not bool:
        assert "tintable" in caplog.text
    if color is None or color == [] or color == ["sage-green", 1]:
        assert "decoration_color" in caplog.text


def test_decoration_manifests_discover_ordered_contain_and_nine_slice_layers(tmp_path: Path) -> None:
    root = tmp_path / "assets" / "decorations"
    single = root / "single"
    _write_png(single / "single.png", "RGB")
    _write_manifest(
        single,
        "decoration.yaml",
        {"format": 1, "id": "single", "layers": [{"image": "single.png"}]},
    )
    multi = root / "multi"
    _write_png(multi / "base.png", "RGBA")
    _write_png(multi / "frame.png", "RGBA")
    _write_manifest(
        multi,
        "decoration.yaml",
        {
            "format": 1,
            "id": "multi",
            "layers": [
                {"image": "base.png", "method": "contain", "condition": "always"},
                {"image": "base.png", "method": "cover", "condition": "always"},
                {
                    "image": "frame.png",
                    "method": "nine-slice",
                    "slices": {"left": 5, "right": 5, "top": 3, "bottom": 3, "horizontal": "crop"},
                    "condition": "qr",
                    "tintable": False,
                },
            ],
        },
    )

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert len(config.decorations["single"].layers) == 1
    assert config.decorations["single"].layers[0].method == "contain"
    assert config.decorations["single"].layers[0].condition == "always"
    assert config.decorations["single"].layers[0].tintable is True
    assert tuple(layer.image.name for layer in config.decorations["multi"].layers) == (
        "base.png",
        "base.png",
        "frame.png",
    )
    assert config.decorations["multi"].layers[1].method == "cover"
    assert config.decorations["multi"].layers[2].nine_slice.horizontal == "crop"
    assert config.decorations["multi"].layers[2].nine_slice.vertical == "stretch"
    assert config.decorations["multi"].layers[2].condition == "qr"
    assert config.decorations["multi"].layers[2].tintable is False


@pytest.mark.parametrize(
    ("category", "manifest_name"),
    [("backgrounds", "background.yaml"), ("decorations", "decoration.yaml")],
)
def test_anchor_layer_manifests_accept_scale_anchor_and_decoration_properties(
    tmp_path: Path,
    category: str,
    manifest_name: str,
) -> None:
    package = tmp_path / "assets" / category / "anchored"
    _write_png(package / "corner.png", "RGBA")
    layer = {
        "image": "corner.png",
        "method": "anchor",
        "scale": "horizontal",
        "anchor": {"horizontal": "right", "vertical": "top"},
    }
    if category == "decorations":
        layer.update(condition="qr", tintable=False)
    _write_manifest(package, manifest_name, {"format": 1, "id": "anchored", "layers": [layer]})

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    if category == "backgrounds":
        layers = config.backgrounds["anchored"].layers
    else:
        layers = config.decorations["anchored"].layers
    anchored = layers[0]
    assert anchored.method == "anchor"
    assert anchored.scale == "horizontal"
    assert (anchored.anchor.horizontal, anchored.anchor.vertical) == ("right", "top")
    if category == "decorations":
        assert anchored.condition == "qr"
        assert anchored.tintable is False


@pytest.mark.parametrize(
    ("definition", "diagnostic"),
    [
        ({"method": "anchor", "anchor": {"horizontal": "left", "vertical": "top"}}, ".scale"),
        (
            {
                "method": "anchor",
                "scale": "diagonal",
                "anchor": {"horizontal": "left", "vertical": "top"},
            },
            ".scale",
        ),
        ({"method": "anchor", "scale": "none"}, ".anchor"),
        (
            {"method": "anchor", "scale": "none", "anchor": {"horizontal": "left"}},
            ".anchor.vertical",
        ),
        (
            {"method": "anchor", "scale": "none", "anchor": {"vertical": "top"}},
            ".anchor.horizontal",
        ),
        (
            {"method": "anchor", "scale": "none", "anchor": {"horizontal": "middle", "vertical": "top"}},
            ".anchor.horizontal",
        ),
        (
            {"method": "anchor", "scale": "none", "anchor": {"horizontal": "left", "vertical": "middle"}},
            ".anchor.vertical",
        ),
        (
            {
                "method": "anchor",
                "scale": "none",
                "anchor": {"horizontal": "left", "vertical": "top"},
                "slices": {},
            },
            ".slices",
        ),
        (
            {
                "method": "anchor",
                "scale": "none",
                "anchor": {"horizontal": "left", "vertical": "top", "depth": "near"},
            },
            ".anchor.depth",
        ),
        ({"method": "contain", "scale": "none"}, ".scale"),
        ({"method": "contain", "anchor": {"horizontal": "left", "vertical": "top"}}, ".anchor"),
        ({"method": "cover", "anchor": {"horizontal": "right", "vertical": "bottom"}}, ".anchor"),
        (
            {
                "method": "nine-slice",
                "slices": {"left": 1, "right": 1, "top": 1, "bottom": 1},
                "scale": "none",
            },
            ".scale",
        ),
    ],
)
@pytest.mark.parametrize(
    ("category", "manifest_name"),
    [("backgrounds", "background.yaml"), ("decorations", "decoration.yaml")],
)
def test_invalid_layer_transformations_exclude_backgrounds_and_decorations(
    tmp_path: Path,
    caplog,
    definition: dict[str, object],
    diagnostic: str,
    category: str,
    manifest_name: str,
) -> None:
    package = tmp_path / "assets" / category / "invalid"
    _write_png(package / "image.png")
    _write_manifest(
        package,
        manifest_name,
        {"format": 1, "id": "invalid", "layers": [{"image": "image.png", **definition}]},
    )

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    registry = config.backgrounds if category == "backgrounds" else config.decorations
    assert "invalid" not in registry
    assert diagnostic in caplog.text


@pytest.mark.parametrize(
    ("layers", "diagnostic"),
    [
        (None, ".layers"),
        ([], ".layers"),
        ([{"method": "contain"}], ".image"),
        ([{"image": "border.png", "method": "fit"}], ".method"),
        ([{"image": "border.png", "method": "cover", "slices": {}}], ".slices"),
        ([{"image": "border.png", "method": "contain", "condition": "sometimes"}], ".condition"),
        (
            [{"image": "border.png", "method": "contain", "slices": {"left": 1}}],
            ".slices",
        ),
        (
            [{"image": "border.png", "method": "nine-slice"}],
            ".slices",
        ),
        (
            [{"image": "border.png", "method": "nine-slice", "slices": []}],
            ".slices",
        ),
        (
            [{"image": "border.png", "method": "nine-slice", "nine_slice": {"left": 1}}],
            ".slices",
        ),
        (
            [
                {
                    "image": "border.png",
                    "method": "nine-slice",
                    "slices": {"left": True, "right": 1, "top": 1, "bottom": 1},
                }
            ],
            ".slices.left",
        ),
        (
            [
                {
                    "image": "border.png",
                    "method": "nine-slice",
                    "slices": {"left": 1.5, "right": 1, "top": 1, "bottom": 1},
                }
            ],
            ".slices.left",
        ),
        (
            [
                {
                    "image": "border.png",
                    "method": "nine-slice",
                    "slices": {"left": -1, "right": 1, "top": 1, "bottom": 1},
                }
            ],
            ".slices.left",
        ),
        (
            [
                {
                    "image": "border.png",
                    "method": "nine-slice",
                    "slices": {
                        "left": 1,
                        "right": 1,
                        "top": 1,
                        "bottom": 1,
                        "horizontal": "tile",
                    },
                }
            ],
            ".slices.horizontal",
        ),
        (
            [
                {
                    "image": "border.png",
                    "method": "nine-slice",
                    "slices": {"left": 10, "right": 10, "top": 1, "bottom": 1},
                }
            ],
            ".slices",
        ),
        ([{"image": "../outside.png", "method": "contain"}], ".image"),
        ([{"image": "/tmp/outside.png", "method": "contain"}], ".image"),
        ([{"image": "C:/outside.png", "method": "contain"}], ".image"),
        ([{"image": "border.png", "method": "contain", "tintable": "false"}], None),
    ],
)
def test_invalid_layer_definitions_exclude_only_the_decoration(
    tmp_path: Path,
    caplog,
    layers: object,
    diagnostic: str | None,
) -> None:
    root = tmp_path / "assets" / "decorations"
    bad = root / "bad"
    good = root / "good"
    _write_png(bad / "border.png")
    _write_manifest(bad, "decoration.yaml", {"format": 1, "id": "bad", "layers": layers})
    _write_png(good / "good.png")
    _write_manifest(
        good,
        "decoration.yaml",
        {"format": 1, "id": "good", "layers": [{"image": "good.png", "method": "contain"}]},
    )

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert "good" in config.decorations
    if diagnostic is None:
        assert "bad" in config.decorations
        assert config.decorations["bad"].layers[0].tintable is True
        assert ".tintable" in caplog.text
    else:
        assert "bad" not in config.decorations
        assert diagnostic in caplog.text


def test_decoration_layer_symlink_cannot_escape_its_package(tmp_path: Path, caplog) -> None:
    outside = _write_png(tmp_path / "outside.png")
    package = tmp_path / "assets" / "decorations" / "linked"
    package.mkdir(parents=True)
    try:
        (package / "escape.png").symlink_to(outside)
    except OSError as error:
        pytest.skip(f"symlink creation is unavailable: {error}")
    _write_manifest(
        package,
        "decoration.yaml",
        {"format": 1, "id": "linked", "layers": [{"image": "escape.png", "method": "contain"}]},
    )

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert "linked" not in config.decorations
    assert "resolves outside its asset package" in caplog.text


def test_unreadable_decoration_layer_does_not_abort_unrelated_discovery(
    tmp_path: Path,
    monkeypatch,
    caplog,
) -> None:
    root = tmp_path / "assets" / "decorations"
    bad = root / "oversized"
    good = root / "usable"
    bad_image = _write_png(bad / "image.png")
    _write_manifest(
        bad,
        "decoration.yaml",
        {"format": 1, "id": "oversized", "layers": [{"image": "image.png", "method": "contain"}]},
    )
    _write_png(good / "image.png")
    _write_manifest(
        good,
        "decoration.yaml",
        {"format": 1, "id": "usable", "layers": [{"image": "image.png", "method": "contain"}]},
    )
    original_open = Image.open

    def reject_oversized(fp, *args, **kwargs):
        if getattr(fp, "name", None) == str(bad_image):
            raise Image.DecompressionBombError("test image exceeds configured pixel limit")
        return original_open(fp, *args, **kwargs)

    monkeypatch.setattr(Image, "open", reject_oversized)

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert "oversized" not in config.decorations
    assert "usable" in config.decorations
    assert "exceeds configured pixel limit" in caplog.text


def test_qr_placement_metadata_does_not_exclude_decoration_and_policy_is_loaded(tmp_path: Path, caplog) -> None:
    package = tmp_path / "assets" / "decorations" / "frame"
    _write_png(package / "frame.png", "RGBA")
    _write_manifest(
        package,
        "decoration.yaml",
        {
            "format": 1,
            "id": "frame",
            "layers": [{"image": "frame.png", "method": "contain"}],
            "qr_ready": False,
            "qr_from_left": True,
            "qr_centered": ["horizontal", "vertical"],
        },
    )
    config_data = _config_data()
    config_data["presentation"] = {"qr": {"external": "external payload", "internal": None}}

    config = load_application_config(_write_config(tmp_path / "config.yaml", config_data))

    assert dict(config.qr_defaults) == {"external": "external payload", "internal": None}
    decoration = config.decorations["frame"]
    assert decoration.qr_ready is False
    assert decoration.qr_positioning == {
        "qr_from_left": True,
        "qr_centered": ["horizontal", "vertical"],
    }
    assert "frame" in config.decorations
    assert "qr_from_left" not in caplog.text


def test_malformed_qr_ready_uses_enabled_default_without_excluding_decoration(tmp_path: Path, caplog) -> None:
    package = tmp_path / "assets" / "decorations" / "frame"
    _write_png(package / "frame.png", "RGBA")
    _write_manifest(
        package,
        "decoration.yaml",
        {
            "format": 1,
            "id": "frame",
            "layers": [{"image": "frame.png", "method": "contain"}],
            "qr_ready": "false",
        },
    )

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert config.decorations["frame"].qr_ready is True
    assert "qr_ready" in caplog.text


@pytest.mark.parametrize(
    "font_faces",
    [None, [], "bad", {"byline": "italic"}, {"source": None}, {"quotation": ""}, {"source": "bad face"}],
)
def test_invalid_role_face_preferences_do_not_exclude_font_or_decoration(
    tmp_path: Path, caplog, font_faces: object
) -> None:
    font_dir = tmp_path / "assets" / "fonts" / "literary"
    font_dir.mkdir(parents=True)
    write_font_bundle(font_dir, "literary")
    _write_manifest(
        font_dir,
        "font.yaml",
        {
            "format": 1,
            "id": "literary",
            "faces": {"regular": "Regular.ttf"},
            "font_faces": font_faces,
        },
    )
    decoration_dir = tmp_path / "assets" / "decorations" / "border"
    _write_png(decoration_dir / "border.png", "RGBA")
    _write_manifest(
        decoration_dir,
        "decoration.yaml",
        {
            "format": 1,
            "id": "border",
            "layers": [{"image": "border.png", "method": "contain"}],
            "font_faces": font_faces,
        },
    )

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert "literary" in config.fonts
    assert config.fonts["literary"].font_faces == {}
    assert "border" in config.decorations
    assert config.decorations["border"].font_faces == {}
    assert "font_faces" in caplog.text


def test_invalid_optional_font_faces_do_not_exclude_a_bundle(tmp_path: Path, caplog) -> None:
    package = tmp_path / "assets" / "fonts" / "literary"
    package.mkdir(parents=True)
    write_font_bundle(package, "literary")
    (package / "Broken.ttf").write_bytes(b"not a font")
    _write_manifest(
        package,
        "font.yaml",
        {
            "format": 1,
            "id": "literary",
            "faces": {
                "regular": "Regular.ttf",
                "missing": "Missing.ttf",
                "broken": "Broken.ttf",
            },
        },
    )

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert set(config.fonts["literary"].faces) == {"regular"}
    assert "literary" in config.fonts
    assert "this face is excluded" in caplog.text


def test_invalid_regular_font_face_excludes_its_bundle(tmp_path: Path, caplog) -> None:
    package = tmp_path / "assets" / "fonts" / "unusable"
    (package / "Regular.ttf").parent.mkdir(parents=True)
    (package / "Regular.ttf").write_bytes(b"not a font")
    _write_manifest(
        package,
        "font.yaml",
        {"format": 1, "id": "unusable", "faces": {"regular": "Regular.ttf"}},
    )

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert "unusable" not in config.fonts
    assert "a usable regular face is required" in caplog.text


def test_all_duplicate_custom_identifiers_are_excluded(tmp_path: Path, caplog) -> None:
    root = tmp_path / "assets" / "backgrounds"
    _write_png(root / "a" / "duplicate.png")
    _write_png(root / "b" / "duplicate.png")

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert "duplicate" not in config.backgrounds
    assert "share identifier 'duplicate'; all are excluded" in caplog.text


@pytest.mark.parametrize(
    ("identifier", "image", "expected_diagnostic"),
    [
        ("bad name", "image.png", "identifier"),
        ("escaped", "../outside.png", "within its asset package"),
        ("bad-separators", r"folder\image.png", "forward slashes"),
        ("future", "image.png", "manifest version 1"),
    ],
)
def test_invalid_background_manifests_are_isolated(
    tmp_path: Path, identifier: str, image: str, expected_diagnostic: str, caplog
) -> None:
    package = tmp_path / "assets" / "backgrounds" / "package"
    _write_png(package / "image.png")
    _write_manifest(
        package,
        "background.yaml",
        {"format": 2 if identifier == "future" else 1, "id": identifier, "layers": [{"image": image}]},
    )
    _write_png(tmp_path / "assets" / "backgrounds" / "good.png")

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert "good" in config.backgrounds
    assert identifier not in config.backgrounds
    assert expected_diagnostic in caplog.text


def test_manifest_symlink_cannot_escape_its_package(tmp_path: Path, caplog) -> None:
    outside = _write_png(tmp_path / "outside.png")
    package = tmp_path / "assets" / "backgrounds" / "linked"
    package.mkdir(parents=True)
    try:
        (package / "escape.png").symlink_to(outside)
    except OSError as error:
        pytest.skip(f"symlink creation is unavailable: {error}")
    _write_manifest(
        package,
        "background.yaml",
        {"format": 1, "id": "linked", "layers": [{"image": "escape.png"}]},
    )

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert "linked" not in config.backgrounds
    assert "resolves outside its asset package" in caplog.text


def test_asset_symlinks_are_not_followed_during_discovery(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    _write_png(outside / "linked.png")
    _write_manifest(
        outside / "package",
        "background.yaml",
        {"format": 1, "id": "linked-package", "layers": [{"image": "image.png"}]},
    )
    _write_png(outside / "package" / "image.png")
    asset_root = tmp_path / "assets" / "backgrounds"
    asset_root.mkdir(parents=True)
    try:
        (asset_root / "linked.png").symlink_to(outside / "linked.png")
        (asset_root / "linked-package").symlink_to(outside / "package", target_is_directory=True)
    except OSError as error:
        pytest.skip(f"symlinks are unavailable: {error}")

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert "linked" not in config.backgrounds
    assert "linked-package" not in config.backgrounds


def _write_discovery_package(directory: Path, category: str, identifier: str) -> Path:
    if category == "fonts":
        write_font_bundle(directory, identifier)
        return directory / "font.yaml"
    _write_png(directory / "image.png")
    name = "background.yaml" if category == "backgrounds" else "decoration.yaml"
    return _write_manifest(directory, name, {"format": 1, "id": identifier, "layers": [{"image": "image.png"}]})


@pytest.mark.parametrize("category", ["fonts", "backgrounds", "decorations"])
def test_deeply_nested_manifest_is_excluded_independently(tmp_path: Path, caplog, category: str) -> None:
    config_path = _write_config(tmp_path / "config.yaml")
    root = tmp_path / "assets" / category
    _write_discovery_package(root / "ordinary", category, "ordinary-resource")
    manifest = _write_discovery_package(root / "deep", category, "deep-resource")
    manifest.write_text("deep: " + "[" * 2000 + "0" + "]" * 2000, encoding="utf-8")

    registry = getattr(load_application_config(config_path), category)

    assert "ordinary-resource" in registry
    assert "deep-resource" not in registry
    assert str(manifest) in caplog.text
    assert "deeply nested" in caplog.text


@pytest.mark.parametrize("category", ["fonts", "backgrounds", "decorations"])
@pytest.mark.parametrize("blocked_part", ["category", "directory", "manifest"])
def test_resource_inspection_failure_is_reported_and_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, category: str, blocked_part: str
) -> None:
    config_path = _write_config(tmp_path / "config.yaml")
    root = tmp_path / "assets" / category
    _write_discovery_package(root / "ordinary", category, "ordinary-resource")
    blocked_dir = root / "blocked"
    manifest = _write_discovery_package(blocked_dir, category, "blocked-resource")
    _write_discovery_package(blocked_dir / "nested", category, "nested-resource")
    _write_png(tmp_path / "assets" / "backgrounds" / "independent.png")
    blocked = {"category": root, "directory": blocked_dir, "manifest": manifest}[blocked_part]
    original_lstat = Path.lstat

    def failing_lstat(path: Path):
        if path == blocked:
            raise PermissionError("inspection denied")
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", failing_lstat)
    with caplog.at_level(logging.WARNING):
        config = load_application_config(config_path)
    registry = getattr(config, category)
    assert "blocked-resource" not in registry
    assert "nested-resource" not in registry
    if blocked_part != "category":
        assert "ordinary-resource" in registry
    if category == "backgrounds" and blocked_part == "category":
        assert "test-font" in config.fonts
    else:
        assert "independent" in config.backgrounds
    assert any(
        record.levelno == logging.WARNING
        and str(blocked) in record.message
        and "inspection denied" in record.message
        and "excluded" in record.message
        for record in caplog.records
    )
    if category == "backgrounds" and blocked_part == "manifest":
        assert "image" not in registry


def test_standalone_background_inspection_failure_is_reported(tmp_path: Path, monkeypatch, caplog) -> None:
    config_path = _write_config(tmp_path / "config.yaml")
    root = tmp_path / "assets" / "backgrounds"
    _write_png(root / "ordinary.png")
    blocked = _write_png(root / "blocked.png")
    original_lstat = Path.lstat

    def failing_lstat(path: Path):
        if path == blocked:
            raise OSError("inspection failed")
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", failing_lstat)
    config = load_application_config(config_path)
    assert "ordinary" in config.backgrounds
    assert "blocked" not in config.backgrounds
    assert str(blocked) in caplog.text
    assert "inspection failed" in caplog.text
    assert "excluded" in caplog.text


def test_absent_asset_paths_do_not_produce_inspection_warnings(tmp_path: Path, caplog) -> None:
    config_path = _write_config(tmp_path / "config.yaml")
    _write_png(tmp_path / "assets" / "backgrounds" / "ordinary.png")
    with caplog.at_level(logging.WARNING):
        config = load_application_config(config_path)
    assert "ordinary" in config.backgrounds
    assert "cannot inspect asset for filesystem redirection" not in caplog.text


def test_asset_parent_inspection_failure_is_reported(tmp_path: Path, monkeypatch, caplog) -> None:
    config_path = _write_config(tmp_path / "config.yaml")
    blocked = tmp_path / "assets"
    original_lstat = Path.lstat

    def failing_lstat(path: Path):
        if path == blocked:
            raise PermissionError("inspection denied")
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", failing_lstat)
    config = load_application_config(config_path)
    assert "test-font" not in config.fonts
    assert "alegreya" in config.fonts
    for category in ("fonts", "backgrounds", "decorations"):
        assert f"assets.{category}.{blocked}" in caplog.text
    assert "inspection denied" in caplog.text
    assert "excluded" in caplog.text


@pytest.mark.parametrize("category", ["fonts", "backgrounds", "decorations"])
@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_resource_discovery_excludes_redirected_directories(
    tmp_path: Path, caplog, category: str, kind: str, symlink_or_skip, junction_or_skip
) -> None:
    config_path = _write_config(tmp_path / "config.yaml")
    root = tmp_path / "assets" / category
    _write_discovery_package(root / "ordinary", category, "ordinary-resource")
    outside = tmp_path / "outside" / category
    _write_discovery_package(outside, category, "redirected-resource")
    link = root / "redirected"
    if kind == "junction":
        junction_or_skip(link, outside)
    else:
        symlink_or_skip(link, outside, directory=True)

    registry = getattr(load_application_config(config_path), category)
    assert "ordinary-resource" in registry
    assert "redirected-resource" not in registry
    assert "cannot inspect asset for filesystem redirection" not in caplog.text


@pytest.mark.parametrize("category", ["fonts", "backgrounds", "decorations"])
def test_resource_discovery_excludes_redirected_manifests(tmp_path: Path, category: str) -> None:
    config_path = _write_config(tmp_path / "config.yaml")
    root = tmp_path / "assets" / category
    _write_discovery_package(root / "ordinary", category, "ordinary-resource")
    manifest = _write_discovery_package(root / "redirected", category, "redirected-resource")
    _write_discovery_package(root / "redirected" / "nested", category, "nested-resource")
    target = tmp_path / f"{category}-manifest.yaml"
    manifest.replace(target)
    try:
        manifest.symlink_to(target)
    except OSError as error:
        pytest.skip(f"symlink creation is unavailable: {error}")

    registry = getattr(load_application_config(config_path), category)
    assert "ordinary-resource" in registry
    assert "redirected-resource" not in registry
    assert "nested-resource" not in registry
    if category == "backgrounds":
        assert "image" not in registry


def test_resource_discovery_excludes_reparse_points(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = _write_config(tmp_path / "config.yaml")
    paths = []
    for category in ("fonts", "backgrounds", "decorations"):
        root = tmp_path / "assets" / category
        _write_discovery_package(root / "ordinary", category, f"ordinary-{category}")
        paths.append(_write_discovery_package(root / "manifest", category, f"manifest-{category}"))
        _write_discovery_package(root / "manifest" / "nested", category, f"nested-{category}")
        directory = root / "directory"
        _write_discovery_package(directory, category, f"directory-{category}")
        paths.append(directory)
    paths.append(_write_png(tmp_path / "assets" / "backgrounds" / "redirected.png"))
    _write_png(tmp_path / "assets" / "backgrounds" / "ordinary.png")
    original_lstat = Path.lstat

    def reparse_lstat(path: Path):
        status = original_lstat(path)
        if path in paths:
            return SimpleNamespace(st_mode=status.st_mode, st_file_attributes=0x400)
        return status

    monkeypatch.setattr(Path, "lstat", reparse_lstat)
    config = load_application_config(config_path)
    for category in ("fonts", "backgrounds", "decorations"):
        registry = getattr(config, category)
        assert f"ordinary-{category}" in registry
        assert f"manifest-{category}" not in registry
        assert f"directory-{category}" not in registry
        assert f"nested-{category}" not in registry
    assert "ordinary" in config.backgrounds
    assert "redirected" not in config.backgrounds
    assert "image" not in config.backgrounds


def test_redirected_assets_root_is_not_traversed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    _write_png(outside / "backgrounds" / "redirected.png")
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(_config_data()), encoding="utf-8")
    try:
        (tmp_path / "assets").symlink_to(outside, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"symlink creation is unavailable: {error}")

    config = load_application_config(tmp_path / "config.yaml")
    assert "redirected" not in config.backgrounds


@pytest.mark.parametrize("category", ["fonts", "backgrounds", "decorations"])
def test_resource_packages_remain_discovery_boundaries(tmp_path: Path, category: str) -> None:
    config_path = _write_config(tmp_path / "config.yaml")
    root = tmp_path / "assets" / category
    _write_discovery_package(root / "outer", category, "outer-resource")
    _write_discovery_package(root / "outer" / "nested", category, "nested-resource")

    registry = getattr(load_application_config(config_path), category)
    assert "outer-resource" in registry
    assert "nested-resource" not in registry
    if category == "backgrounds":
        assert "image" not in registry


@pytest.mark.parametrize(
    "manifest",
    [
        {"format": 2, "id": "wrong-version", "faces": {"regular": "Regular.ttf"}},
        {"format": 1, "id": "no-regular", "faces": {"italic": "Regular.ttf"}},
        {"format": 1, "id": "bad-face", "faces": {"regular face": "Regular.ttf"}},
        {"format": 1, "id": "absolute-face", "faces": {"regular": "/tmp/Regular.ttf"}},
    ],
)
def test_invalid_font_bundles_are_excluded_independently(tmp_path: Path, manifest: dict[str, object], caplog) -> None:
    package = tmp_path / "assets" / "fonts" / str(manifest["id"])
    package.mkdir(parents=True)
    write_font_bundle(package, str(manifest["id"]))
    _write_manifest(package, "font.yaml", manifest)

    config = load_application_config(_write_config(tmp_path / "config.yaml"))

    assert manifest["id"] not in config.fonts
    assert "test-font" in config.fonts
    assert str(manifest["id"]) in caplog.text


def test_unknown_asset_configuration_fields_are_ignored(tmp_path: Path, caplog) -> None:
    baseline = load_application_config(_write_config(tmp_path / "baseline.yaml"))
    data = _config_data(
        fonts={"pools": {"default": ["test-font"]}, "available": {"legacy": "font.ttf"}},
        backgrounds={"pools": {"default": ["none"]}, "available": {"legacy": "paper.png"}},
        decorations={"pools": {"default": ["none"]}, "available": {"legacy": {"image": "border.png"}}},
    )

    config = load_application_config(_write_config(tmp_path / "config.yaml", data))

    assert dict(config.fonts) == dict(baseline.fonts)
    assert dict(config.backgrounds) == dict(baseline.backgrounds)
    assert dict(config.decorations) == dict(baseline.decorations)
    assert caplog.text.count("is not a supported configuration field; it is ignored") == 3
