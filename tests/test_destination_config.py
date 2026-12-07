from __future__ import annotations

import logging
from pathlib import Path

import pytest
import yaml

import refrain.config as config_module
from refrain.config import ApplicationConfigurationError, load_application_config, load_destination_config


def _write(path: Path, data: object) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_destinations_use_shared_parser_without_resource_discovery(tmp_path: Path, monkeypatch, caplog) -> None:
    path = _write(
        tmp_path / "config.yaml",
        {
            "destinations": [
                {
                    "id": "desktop",
                    "type": "window",
                    "audience": "internal",
                    "aspect_ratio": "4:3",
                    "resolution": [9, 7],
                },
                {
                    "id": "panel",
                    "type": "waveshare-13in3-e",
                    "audience": "external",
                    "overrides": {"font": "missing-font", "text_color": "missing-color"},
                },
                {"id": "feed", "type": "publish", "audience": "external"},
                {"id": "other", "type": "publish", "audience": "internal"},
            ],
            "fonts": None,
            "palette": None,
            "storage": None,
            "scheduling": None,
        },
    )

    def forbidden(*args, **kwargs):
        pytest.fail("destination-only loading must not discover resources")

    monkeypatch.setattr(config_module, "files", forbidden)
    monkeypatch.setattr(config_module, "_load_font_resources", forbidden)
    monkeypatch.setattr(config_module, "_load_background_resources", forbidden)
    monkeypatch.setattr(config_module, "_load_decoration_resources", forbidden)
    with caplog.at_level(logging.INFO):
        backends = load_destination_config(path=path)

    assert [backend.type for backend in backends] == ["window", "waveshare-13in3-e", "publish"]
    desktop, panel = backends[0].outputs[0], backends[1].outputs[0]
    assert (desktop.identifier, desktop.audience) == ("desktop", "internal")
    assert (desktop.output_specification.aspect_ratio, desktop.output_specification.requested_output_size) == (
        "4:3",
        (9, 7),
    )
    assert (panel.output_specification.aspect_ratio, panel.output_specification.requested_output_size) == (
        "4:3",
        (1600, 1200),
    )
    assert panel.presentation.font == "missing-font"
    assert [output.identifier for output in backends[2].outputs] == ["feed", "other"]
    assert not caplog.records


@pytest.mark.parametrize(
    "destinations,field",
    [
        ([], "destinations"),
        ([{"id": "x", "type": "window"}], "destinations[0].audience"),
        ([{"id": "x", "type": "unknown", "audience": "internal"}], "destinations[0].type"),
        ([{"id": "x", "type": "window", "audience": "internal", "resolution": [1, 1]}], "destinations[0]"),
        ([{"id": "x", "type": "publish", "audience": "internal", "overrides": {"qr": True}}], "overrides.qr"),
        ([{"id": "x", "type": "publish", "audience": "internal"} for _ in range(2)], "destinations[1].id"),
        (
            [{"id": name, "type": "window", "audience": "internal"} for name in ("a", "b")],
            "destinations[1].type",
        ),
    ],
)
def test_destination_errors_are_fatal(tmp_path: Path, caplog, destinations: object, field: str) -> None:
    path = _write(tmp_path / "config.yaml", {"destinations": destinations})
    with caplog.at_level(logging.WARNING), pytest.raises(ApplicationConfigurationError) as error:
        load_destination_config(path)
    assert field in str(error.value)
    assert all(d.file == path and d.severity == logging.ERROR for d in error.value.diagnostics)
    assert str(path) in caplog.text


def test_destination_warnings_do_not_prevent_success(tmp_path: Path, caplog) -> None:
    path = _write(
        tmp_path / "config.yaml",
        {"destinations": [{"id": "x", "type": "publish", "audience": "internal", "unknown": 1}]},
    )
    with caplog.at_level(logging.WARNING):
        assert load_destination_config(path)[0].outputs[0].identifier == "x"
    assert "destinations[0].unknown" in caplog.text
    assert "ignored" in caplog.text


@pytest.mark.parametrize(
    "contents",
    [
        b"[]",
        b"destinations: []\ndestinations: []",
        b"unrelated: &x [1]\ndestinations: *x",
        b"unrelated: !invalid value",
        b"unrelated: [\n",
        b"destinations: []\n---\nother: value",
        b"\xff",
    ],
)
def test_document_errors_match_application_loader(tmp_path: Path, contents: bytes, caplog) -> None:
    path = tmp_path / "config.yaml"
    path.write_bytes(contents)
    with pytest.raises(ApplicationConfigurationError) as destination_error:
        load_destination_config(path)
    with pytest.raises(ApplicationConfigurationError) as application_error:
        load_application_config(path)
    assert destination_error.value.diagnostics == application_error.value.diagnostics
    assert str(path) in caplog.text


def test_missing_file_is_an_actionable_error(tmp_path: Path) -> None:
    path = tmp_path / "missing.yaml"
    with pytest.raises(ApplicationConfigurationError) as error:
        load_destination_config(path)
    assert error.value.diagnostics[0].field == "$"
    assert "cannot read UTF-8 YAML file" in str(error.value)
    assert error.value.__cause__ is not None


def test_destinations_match_full_configuration(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "config.yaml",
        {
            "destinations": [
                {"id": "feed", "type": "publish", "audience": "external", "overrides": {"qr": "none"}},
                {"id": "desktop", "type": "window", "audience": "internal"},
            ],
            "fonts": {"pools": {"default": ["@builtin"]}},
        },
    )
    assert load_destination_config(path) == load_application_config(path).display_backends
