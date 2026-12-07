from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

import refrain.viewer as viewer
from refrain.display.coordinator import PublicationResult, PublicationStatus
from refrain.display.postprocessing import post_process_destination_image
from refrain.geometry import ResolvedOutputSpecification


@pytest.fixture
def background(tmp_path: Path) -> Path:
    image = Image.new("RGB", (4, 4), (120, 80, 40))
    image.save(tmp_path / "paper.png")
    image.close()
    manifest = tmp_path / "background.yaml"
    manifest.write_text("format: 1\nid: paper\nlayers:\n  - image: paper.png\n", encoding="utf-8")
    return manifest


@pytest.mark.parametrize(
    "options",
    [
        ["--entry", "@preview"],
        ["--publication", "x"],
        ["--image", "x"],
        ["--list-destinations"],
        ["--reveal-stage", "0"],
        ["--audience", "external"],
        ["--font", "font"],
        ["--background", "none"],
        ["--debug-layout"],
        ["--no-qr"],
        ["--config", "config.yaml"],
        ["--config", "config.yaml", "--render-as", "@default"],
        ["--push", "@all", "--resolution", "10", "10"],
        ["--all-day"],
    ],
)
def test_background_conflicting_arguments(options: list[str]) -> None:
    with pytest.raises(SystemExit) as result:
        viewer.main(["--background-file", "background.yaml", *options])
    assert result.value.code == 2


@pytest.mark.parametrize(
    "arguments",
    [
        ["--render-as", "@missing"],
        ["--render-as", "@spectra6", "--aspect", "4:3"],
        ["--render-as", "@default", "--resolution", "10", "10"],
        ["--render-as", "screen", "--audience", "external"],
    ],
)
def test_invalid_profile_and_render_as_arguments(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as result:
        viewer.main(arguments)
    assert result.value.code == 2


def test_background_local_export_is_configuration_independent(
    background: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(viewer, "load_application_config", lambda *a, **k: pytest.fail("loaded config"))
    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: pytest.fail("resolved config paths"))
    output = tmp_path / "result.png"
    assert viewer.main(["--background-file", str(background), "--resolution", "32", "17", "--output", str(output)]) == 0
    with Image.open(output) as image:
        assert image.mode == "RGB"
        assert image.size == (32, 17)
        assert image.getpixel((16, 8)) == (120, 80, 40)


def test_background_default_profile_export_is_full_rgb(background: Path, tmp_path: Path) -> None:
    output = tmp_path / "default.png"
    assert viewer.main(["--background-file", str(background), "--render-as", "@default", "--output", str(output)]) == 0
    with Image.open(output) as image:
        assert image.mode == "RGB"
        assert image.size == (3840, 2400)
        assert image.getpixel((1920, 1200)) == (120, 80, 40)


def test_background_spectra6_export_uses_shared_converter(background: Path, tmp_path: Path) -> None:
    output = tmp_path / "panel.png"
    assert viewer.main(["--background-file", str(background), "--render-as", "@spectra6", "--output", str(output)]) == 0
    resource = viewer.load_background_manifest(background)
    rgb = viewer.render_background_file(resource, ResolvedOutputSpecification("4:3", (1600, 1200)))
    converted = post_process_destination_image("waveshare-13in3-e", rgb)
    try:
        with Image.open(output) as image:
            assert image.mode == "P"
            assert image.size == (1600, 1200)
            assert image.tobytes() == converted.tobytes()
            assert image.getpalette() == converted.getpalette()
    finally:
        converted.close()
        rgb.close()


def test_background_configured_destination_does_not_load_resources(
    background: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import refrain.config as config

    configuration = tmp_path / "config.yaml"
    configuration.write_text(
        "destinations:\n  - id: screen\n    type: window\n    audience: external\n"
        "    aspect_ratio: '4:3'\n    resolution: [40, 30]\n",
        encoding="utf-8",
    )
    for name in ("_load_font_resources", "_load_background_resources", "_load_decoration_resources"):
        monkeypatch.setattr(config, name, lambda *a, **k: pytest.fail("discovered installed resources"))
    monkeypatch.setattr(viewer, "load_application_config", lambda *a, **k: pytest.fail("loaded full config"))
    output = tmp_path / "configured.png"
    assert (
        viewer.main(
            [
                "--background-file",
                str(background),
                "--config",
                str(configuration),
                "--render-as",
                "screen",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    with Image.open(output) as image:
        assert image.mode == "RGB"
        assert image.size == (40, 30)
        assert image.getpixel((20, 15)) == (120, 80, 40)


def test_background_configured_waveshare_uses_shared_conversion(background: Path, tmp_path: Path) -> None:
    configuration = tmp_path / "config.yaml"
    configuration.write_text(
        "destinations:\n  - id: panel\n    type: waveshare-13in3-e\n    audience: internal\n", encoding="utf-8"
    )
    configured = tmp_path / "configured.png"
    profile = tmp_path / "profile.png"
    assert (
        viewer.main(
            [
                "--background-file",
                str(background),
                "--config",
                str(configuration),
                "--render-as",
                "panel",
                "--output",
                str(configured),
            ]
        )
        == 0
    )
    assert (
        viewer.main(["--background-file", str(background), "--render-as", "@spectra6", "--output", str(profile)]) == 0
    )
    with Image.open(configured) as actual, Image.open(profile) as expected:
        assert actual.mode == expected.mode == "P"
        assert actual.size == expected.size == (1600, 1200)
        assert actual.tobytes() == expected.tobytes()
        assert actual.getpalette() == expected.getpalette()


@pytest.mark.parametrize("audience", [None, "external"])
@pytest.mark.parametrize(
    ("profile", "specification", "destination_type"),
    [
        ("@default", ResolvedOutputSpecification("16:10", (3840, 2400)), "window"),
        ("@spectra6", ResolvedOutputSpecification("4:3", (1600, 1200)), "waveshare-13in3-e"),
    ],
)
def test_profiles_preserve_literary_audience(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    audience: str | None,
    profile: str,
    specification: ResolvedOutputSpecification,
    destination_type: str,
) -> None:
    configuration = tmp_path / "config.yaml"
    configuration.write_text("test", encoding="utf-8")
    captured = {}
    monkeypatch.setattr(viewer, "load_application_config", lambda path, **kwargs: captured.update(kwargs) or object())

    def render(_configuration, _selector, specification, **kwargs):
        captured.update(specification=specification, **kwargs)
        return Image.new("RGB", (1, 1))

    monkeypatch.setattr(viewer, "render_preview", render)
    viewer.run_viewer(config_file=configuration, render_as=profile, audience=audience, output=tmp_path / "out.png")
    assert captured["specification"] == specification
    assert captured["presentation_aspects"] == (specification.aspect_ratio,)
    assert captured["audience"] == (audience or "internal")
    assert captured["destination_type"] == destination_type


def test_background_push_shares_variants_across_audiences_and_forwards_hold(
    background: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = ResolvedOutputSpecification("16:10", (30, 20))
    second = ResolvedOutputSpecification("4:3", (20, 15))
    destinations = [
        {
            "identifier": identifier,
            "audience": audience,
            "output_specification": specification,
            "participating": True,
            "withdrawn": False,
            "supports_transient": True,
        }
        for identifier, audience, specification in (
            ("a", "external", first),
            ("b", "internal", first),
            ("c", "external", second),
        )
    ]
    captured = {}

    class Client:
        def __init__(self, _path):
            pass

        def discover(self):
            return destinations

        def publish_transient(self, target, specs, images, *, audiences, on_accepted, all_day):
            captured.update(
                target=target,
                specifications=specs,
                audiences=audiences,
                all_day=all_day,
                shared=images["a"] is images["b"],
                different=images["a"] is not images["c"],
                sizes={key: image.size for key, image in images.items()},
                modes={key: image.mode for key, image in images.items()},
            )
            on_accepted()
            return PublicationResult(PublicationStatus.SUCCEEDED, {key: (True, None) for key in specs})

    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(
        viewer, "resolve_application_paths", lambda: SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")
    )
    monkeypatch.setattr(viewer, "load_application_config", lambda *a, **k: pytest.fail("loaded configuration"))
    assert viewer.main(["--background-file", str(background), "--push", "@all", "--all-day"]) == 0
    assert captured["shared"] and captured["different"] and captured["all_day"]
    assert captured["audiences"] == {"a": "external", "b": "internal", "c": "external"}
    assert captured["sizes"] == {"a": (30, 20), "b": (30, 20), "c": (20, 15)}
    assert set(captured["modes"].values()) == {"RGB"}


def test_background_push_failure_closes_rendered_variants(
    background: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    destinations = [
        {
            "identifier": identifier,
            "audience": "internal",
            "output_specification": ResolvedOutputSpecification("4:3", size),
            "participating": True,
            "withdrawn": False,
            "supports_transient": True,
        }
        for identifier, size in (("a", (20, 15)), ("b", (40, 30)))
    ]
    image = Image.new("RGB", (20, 15))

    class Client:
        def __init__(self, _path):
            pass

        def discover(self):
            return destinations

        def publish_transient(self, *args, **kwargs):
            pytest.fail("failed render must not publish")

    def render(_resource, specification):
        if specification.requested_output_size == (20, 15):
            return image
        raise ValueError("transformation failed")

    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(
        viewer, "resolve_application_paths", lambda: SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")
    )
    monkeypatch.setattr(viewer, "render_background_file", render)
    assert viewer.main(["--background-file", str(background), "--push", "@all"]) == 1
    with pytest.raises(ValueError, match="closed"):
        image.getpixel((0, 0))
    assert "transformation failed" in capsys.readouterr().err


def test_invalid_background_fails_without_fallback(background: Path, tmp_path: Path, capsys) -> None:
    background.write_text("format: 1\nid: paper\nlayers:\n  - image: missing.png\n", encoding="utf-8")
    output = tmp_path / "result.png"
    assert viewer.main(["--background-file", str(background), "--output", str(output)]) == 1
    assert not output.exists()
    assert "background" in capsys.readouterr().err
