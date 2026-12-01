from __future__ import annotations

import json
import logging
import struct
import zlib
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from resource_helpers import write_font_bundle

import refrain.application as application
import refrain.display
import refrain.local_time as local_time
import refrain.preparation as preparation
import refrain.publication_metadata as publication_metadata
import refrain.viewer as viewer
from refrain.checkpoint import build_content_checkpoint
from refrain.config import ApplicationConfiguration, ApplicationConfigurationError, load_application_config
from refrain.content import load_content_library
from refrain.display.coordinator import PublicationResult, PublicationStatus
from refrain.geometry import ResolvedOutputSpecification
from refrain.persistence import PersistentState
from refrain.preparation import PresentationOverrides, prepare_daily_images, resolve_canonical_presentation
from refrain.presentation import build_presentation_snapshot
from refrain.publication_metadata import (
    finalize_publication_metadata,
    serialize_publication_metadata,
)
from refrain.renderer import CompositionVisibility
from refrain.runtime_control import (
    RuntimeAuthenticationError,
    RuntimeProtocolError,
    RuntimeUnavailable,
    RuntimeUnconfirmed,
    RuntimeUnsupportedProtocol,
)
from refrain.scheduling import resolve_reveal_stages

_CONFIG = """\
destinations:
  - id: configured-output
    type: publish
    audience: internal
scheduling:
  day_start: "06:00"
presentation:
  information_view:
    duration: 0
fonts:
  pools:
    default: ["test-font"]
text:
  min_font_size: 28
  max_font_size: 100
storage:
  content: content
  state: state.json
  history: history.jsonl
  artifacts: artifacts
"""

_ENTRY = """\
id: requested-entry
priority: 100
eligibility:
  - year: 2000
    month: 1
    day: 1
source: "A source"
attribution: "An author"
quotations:
  - "First quotation."
  - "Second quotation."
"""


@pytest.mark.parametrize("option", ["--font", "--background", "--decoration", "--text-color", "--tint"])
@pytest.mark.parametrize("pool", ["@default", "@nested"])
def test_viewer_rejects_empty_configured_default_and_nested_pools(
    tmp_path: Path, capsys, option: str, pool: str
) -> None:
    config, _ = _workspace(tmp_path)
    text = _CONFIG.replace(
        'default: ["test-font"]',
        'default: ["@empty"]\n    empty: []\n    nested: ["@default"]',
    ).replace(
        "text:\n",
        'text:\n  colors:\n    pools:\n      default: ["@empty"]\n      empty: []\n      nested: ["@default"]\n',
    )
    text += (
        '\nbackgrounds:\n  pools:\n    default: ["@empty"]\n    empty: []\n    nested: ["@default"]\n'
        'decorations:\n  pools:\n    default: ["@empty"]\n    empty: []\n    nested: ["@default"]\n'
        '  colors:\n    pools:\n      default: ["@empty"]\n      empty: []\n      nested: ["@default"]\n'
    )
    config.write_text(text, encoding="utf-8")

    assert viewer.main(["--config", str(config), "--output", str(tmp_path / "out.png"), option, pool]) == 1
    assert f"pool reference '{pool}' has no selectable candidates" in capsys.readouterr().err
    assert not (tmp_path / "out.png").exists()


def _workspace(root: Path, *, with_entry: bool = True) -> tuple[Path, Path]:
    config = root / "config.yaml"
    config.write_text(_CONFIG, encoding="utf-8")
    write_font_bundle(root / "assets" / "fonts" / "test-font")
    content = root / "content"
    content.mkdir()
    if with_entry:
        (content / "entry.yaml").write_text(_ENTRY, encoding="utf-8")
    return config, content


def _completed_publication(
    root: Path,
    *,
    stage: CompositionVisibility = CompositionVisibility(),
    specification: ResolvedOutputSpecification | None = None,
    entry_text: str = _ENTRY,
    configuration_text: str = _CONFIG,
    overrides: PresentationOverrides | None = None,
    resource_setup: Callable[[Path], None] | None = None,
    qr: dict[str, object] | None = None,
) -> tuple[Path, Path, Path, dict[str, object]]:
    config_path, content_directory = _workspace(root)
    config_path.write_text(configuration_text, encoding="utf-8")
    (content_directory / "entry.yaml").write_text(entry_text, encoding="utf-8")
    if resource_setup is not None:
        resource_setup(root)
    configuration = load_application_config(config_path)
    entry, quotation = viewer._select_entry(configuration, ("requested-entry", 2))
    snapshot = build_presentation_snapshot(configuration, entry, quotation, date(2026, 11, 16))
    output = specification or ResolvedOutputSpecification("16:10", (320, 200))
    checkpoint = build_content_checkpoint(
        PersistentState(1, snapshot, frozenset({snapshot.quotation_identity}), 0),
        [] if qr is None else [qr],
    )
    checkpoint["presentation"] = resolve_canonical_presentation(snapshot, configuration, overrides=overrides)
    captured: dict[str, tuple[dict[str, object], ...]] = {}
    images = prepare_daily_images(
        snapshot,
        (stage,),
        configuration,
        (output,),
        selection_revision=1,
        on_metadata=lambda _specification, documents: captured.update(documents=documents),
        canonical_presentation=checkpoint["presentation"],
        qr_declaration=qr,
    )
    try:
        prepared = captured["documents"][0]
    finally:
        for variant in images.values():
            for image in variant:
                image.close()
    completed = finalize_publication_metadata(
        checkpoint,
        publication_type="scheduled",
        publication_id="test-publication",
        published_at=datetime(2026, 11, 16, 6, 0, tzinfo=timezone.utc),
        destination_id="test-destination",
        output_specification=output,
        audience="internal",
        selection_revision=prepared["selection_revision"],
        visibility=prepared["visibility"],
        effective_presentation=prepared["effective_presentation"],
        rendered_qr=prepared["rendered_qr"],
        prepared_output_specification=prepared["output_specification"],
    )
    publication_path = root / "publication.json"
    publication_path.write_text(
        serialize_publication_metadata(completed, stage="scheduled", audience="internal"),
        encoding="utf-8",
    )
    return config_path, content_directory, publication_path, completed


def _capture_rendered_bounds(
    monkeypatch: pytest.MonkeyPatch,
    configuration: ApplicationConfiguration,
    selector: tuple[str, int],
    specification: ResolvedOutputSpecification,
    overrides: PresentationOverrides | None = None,
) -> tuple[int, int]:
    bounds: list[tuple[int, int]] = []
    layout = preparation.layout_composition

    def capture(*args, **kwargs):
        bounds.append((args[4], args[5]))
        return layout(*args, **kwargs)

    monkeypatch.setattr(preparation, "layout_composition", capture)
    image = viewer.render_preview(configuration, selector, specification, overrides=overrides)
    image.close()
    assert len(bounds) == 1
    return bounds[0]


@pytest.mark.parametrize("value", ["-1", "3", "true", "1.0", "abc", ""])
def test_reveal_stage_rejects_invalid_indexes(value: str) -> None:
    with pytest.raises(SystemExit) as error:
        viewer.main(["--entry", "@preview", "--reveal-stage", value])
    assert error.value.code == 2


@pytest.mark.parametrize("value", [True, -1, 3, 1.0, "1"])
def test_render_preview_rejects_invalid_reveal_stage_types(tmp_path: Path, value: object) -> None:
    config, _ = _workspace(tmp_path)
    with pytest.raises(viewer.ViewerError, match="integer from 0 through 2"):
        viewer.render_preview(load_application_config(config), reveal_stage=value)


@pytest.mark.parametrize(
    "mode", [("--publication", "publication.json"), ("--image", "image.png"), ("--push", "x"), ("--list-destinations",)]
)
@pytest.mark.parametrize("stage", ["0", "2"])
def test_reveal_stage_rejects_incompatible_modes(mode: tuple[str, ...], stage: str) -> None:
    with pytest.raises(SystemExit) as error:
        viewer.main(["--entry", "@preview", "--reveal-stage", stage, *mode])
    assert error.value.code == 2


def test_reveal_stage_requires_explicit_entry() -> None:
    with pytest.raises(SystemExit) as error:
        viewer.main(["--reveal-stage", "0"])
    assert error.value.code == 2


def test_reveal_stage_cumulative_visibility_and_stable_geometry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _ = _workspace(tmp_path)
    configuration = load_application_config(config)
    specification = ResolvedOutputSpecification("16:10", (320, 200))
    layouts = []
    stages = []
    render = preparation.render_reveal_stages

    def capture(background, font, layout, visibility, **kwargs):
        layouts.append(layout)
        stages.append(visibility)
        return render(background, font, layout, visibility, **kwargs)

    monkeypatch.setattr(preparation, "render_reveal_stages", capture)
    images = [
        viewer.render_preview(configuration, ("requested-entry", 1), specification, reveal_stage=stage)
        for stage in (0, 1, 2, None)
    ]
    try:
        assert stages == [
            (CompositionVisibility(),),
            (CompositionVisibility(source=True),),
            (CompositionVisibility(source=True, attribution=True),),
            (CompositionVisibility(source=True, attribution=True),),
        ]
        assert layouts.count(layouts[0]) == len(layouts)
        assert images[0].tobytes() != images[1].tobytes() != images[2].tobytes()
        assert images[2].tobytes() == images[3].tobytes()
    finally:
        for image in images:
            image.close()


@pytest.mark.parametrize(
    ("entry_changes", "expected"),
    [
        ('reveal:\n  source: "09:00"\n  attribution: "09:00"\n', CompositionVisibility(source=True, attribution=True)),
        ('reveal:\n  source: "06:00"\n  attribution: "06:00"\n', CompositionVisibility(source=True, attribution=True)),
        ("", CompositionVisibility(source=True)),
        ("no-fields", CompositionVisibility()),
    ],
)
def test_reveal_stage_falls_back_for_coincident_or_absent_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, entry_changes: str, expected: CompositionVisibility
) -> None:
    config, content = _workspace(tmp_path)
    entry = _ENTRY
    if not entry_changes or entry_changes == "no-fields":
        entry = entry.replace('attribution: "An author"\n', "")
    if entry_changes == "no-fields":
        entry = entry.replace('source: "A source"\n', "")
    else:
        entry += entry_changes
    (content / "entry.yaml").write_text(entry, encoding="utf-8")
    captured = []
    prepare = viewer.prepare_daily_images

    def capture(snapshot, stages, *args, **kwargs):
        captured.append(stages)
        return prepare(snapshot, stages, *args, **kwargs)

    monkeypatch.setattr(viewer, "prepare_daily_images", capture)
    image = viewer.render_preview(
        load_application_config(config),
        ("requested-entry", 1),
        ResolvedOutputSpecification("16:10", (320, 200)),
        reveal_stage=2,
    )
    image.close()
    assert captured == [(expected,)]
    final = 0 if entry_changes == "no-fields" or 'source: "06:00"' in entry_changes else 1
    assert f"requested reveal stage 2 exceeds final available stage {final}" in caplog.text


def test_reveal_stage_uses_current_logical_date_and_entry_schedule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, content = _workspace(tmp_path)
    (content / "entry.yaml").write_text(
        _ENTRY + 'reveal:\n  source: "09:00"\n  attribution: "09:00"\n', encoding="utf-8"
    )
    current = datetime(2026, 11, 25, 5, 59, tzinfo=timezone.utc)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.astimezone(tz)

    monkeypatch.setattr(viewer, "datetime", FixedDateTime)
    monkeypatch.setattr(local_time, "local_wall_time", lambda instant: instant.replace(tzinfo=None))
    monkeypatch.setattr(
        local_time, "resolve_local_time", lambda day, wall: datetime.combine(day, wall, tzinfo=timezone.utc)
    )
    captured = []
    prepare = viewer.prepare_daily_images

    def capture(snapshot, stages, *args, **kwargs):
        captured.append((snapshot, stages))
        return prepare(snapshot, stages, *args, **kwargs)

    monkeypatch.setattr(viewer, "prepare_daily_images", capture)
    image = viewer.render_preview(
        load_application_config(config),
        ("requested-entry", 1),
        ResolvedOutputSpecification("16:10", (320, 200)),
        reveal_stage=1,
    )
    image.close()
    snapshot, stages = captured[0]
    assert snapshot.display_date == date(2026, 11, 24)
    assert snapshot.reveal_schedule["source"] == snapshot.reveal_schedule["attribution"] == "09:00"
    assert stages == (CompositionVisibility(source=True, attribution=True),)


def test_reveal_stage_captures_invocation_time_before_loading_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _ = _workspace(tmp_path)
    clock = [datetime(2026, 11, 25, 5, 59, tzinfo=timezone.utc)]
    calls = []

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            calls.append(clock[0])
            return clock[0].astimezone(tz)

    monkeypatch.setattr(viewer, "datetime", FixedDateTime)
    monkeypatch.setattr(local_time, "local_wall_time", lambda instant: instant.replace(tzinfo=None))
    monkeypatch.setattr(
        local_time, "resolve_local_time", lambda day, wall: datetime.combine(day, wall, tzinfo=timezone.utc)
    )
    load = viewer.load_application_config

    def load_after_boundary(path, **kwargs):
        clock[0] = datetime(2026, 11, 25, 6, 1, tzinfo=timezone.utc)
        return load(path, **kwargs)

    monkeypatch.setattr(viewer, "load_application_config", load_after_boundary)
    captured = []
    prepare = viewer.prepare_daily_images

    def capture(snapshot, *args, **kwargs):
        captured.append(snapshot.display_date)
        return prepare(snapshot, *args, **kwargs)

    monkeypatch.setattr(viewer, "prepare_daily_images", capture)
    assert (
        viewer.main(
            [
                "--config",
                str(config),
                "--entry",
                "@preview",
                "--reveal-stage",
                "0",
                "--resolution",
                "320",
                "200",
                "--output",
                str(tmp_path / "output.png"),
            ]
        )
        == 0
    )
    assert calls == [datetime(2026, 11, 25, 5, 59, tzinfo=timezone.utc)]
    assert captured == [date(2026, 11, 24)]


def test_reveal_stage_coalesces_distinct_wall_times_at_same_instant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    config, content = _workspace(tmp_path)
    (content / "entry.yaml").write_text(
        _ENTRY + 'reveal:\n  source: "09:00"\n  attribution: "10:00"\n', encoding="utf-8"
    )
    resolved = []

    def resolve(day, wall):
        resolved.append((day, wall))
        if wall.hour == 9:
            wall = wall.replace(hour=10)
        return datetime.combine(day, wall, tzinfo=timezone.utc)

    monkeypatch.setattr(local_time, "local_wall_time", lambda instant: instant.replace(tzinfo=None))
    monkeypatch.setattr(local_time, "resolve_local_time", resolve)
    captured = []
    prepare = viewer.prepare_daily_images

    def capture(snapshot, stages, *args, **kwargs):
        captured.append(stages)
        return prepare(snapshot, stages, *args, **kwargs)

    monkeypatch.setattr(viewer, "prepare_daily_images", capture)
    image = viewer.render_preview(
        load_application_config(config),
        ("requested-entry", 1),
        ResolvedOutputSpecification("16:10", (320, 200)),
        reveal_stage=2,
    )
    image.close()
    assert {wall.hour for _, wall in resolved} >= {6, 9, 10}
    assert captured == [(CompositionVisibility(source=True, attribution=True),)]
    assert "requested reveal stage 2 exceeds final available stage 1" in caplog.text


@pytest.mark.parametrize("render_as", [False, True])
def test_reveal_stage_export_and_window_are_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, render_as: bool
) -> None:
    config, _ = _workspace(tmp_path)
    config.write_text(
        _CONFIG.replace(
            "  - id: configured-output\n    type: publish\n    audience: internal\n",
            '  - id: window\n    type: window\n    audience: internal\n    aspect_ratio: "4:3"\n'
            "    resolution: [320, 240]\n",
        ),
        encoding="utf-8",
    )
    sentinels = {
        tmp_path / "state.json" / "state.json": b"state",
        tmp_path / "state.json" / "publication.json": b"checkpoint",
        tmp_path / "state.json" / "global-history.jsonl": b"history",
        tmp_path / "artifacts" / "sentinel": b"artifact",
    }
    for path, contents in sentinels.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
    monkeypatch.setattr(viewer, "RuntimeControlClient", lambda *_args, **_kwargs: pytest.fail("runtime was accessed"))
    monkeypatch.setattr(
        refrain.display, "create_display_backend", lambda *_args, **_kwargs: pytest.fail("backend was accessed")
    )
    windows = []
    monkeypatch.setattr(viewer, "show_preview_window", lambda image: windows.append(image.size))
    output = tmp_path / "stage.png"
    geometry = ["--render-as", "window"] if render_as else ["--resolution", "320", "200"]
    assert (
        viewer.main(
            ["--config", str(config), "--entry", "@preview", "--reveal-stage", "0", "--output", str(output), "--window"]
            + geometry
        )
        == 0
    )
    with Image.open(output) as image:
        assert image.size == ((320, 240) if render_as else (320, 200))
        assert windows == [image.size]
    assert {path: path.read_bytes() for path in sentinels} == sentinels


@pytest.mark.parametrize(
    ("selector", "expected"),
    [
        ("johnson-maggie", ("johnson-maggie", 1)),
        ("johnson-maggie:1", ("johnson-maggie", 1)),
        ("johnson-maggie:6", ("johnson-maggie", 6)),
        ("@preview", ("@preview", 1)),
        ("@preview:2", ("@preview", 2)),
    ],
)
def test_entry_selector_supports_exact_ids_and_one_based_indexes(selector: str, expected: tuple[str, int]) -> None:
    assert viewer.parse_entry_selector(selector) == expected


@pytest.mark.parametrize("selector", ["", ":1", "entry:", "entry:0", "entry:-1", "entry:1.0", "entry:abc", "entry:1:2"])
def test_entry_selector_rejects_malformed_or_nonpositive_indexes(selector: str) -> None:
    with pytest.raises(viewer.argparse.ArgumentTypeError):
        viewer.parse_entry_selector(selector)


@pytest.mark.parametrize(
    ("option", "expected"),
    [
        ("--min-font-size", 48),
        ("--max-font-size", 120),
    ],
)
def test_font_size_options_accept_positive_integers(option: str, expected: int) -> None:
    arguments = viewer._parser().parse_args([option, str(expected)])

    assert getattr(arguments, option[2:].replace("-", "_")) == expected


def test_font_size_options_can_be_supplied_together() -> None:
    arguments = viewer._parser().parse_args(["--min-font-size", "48", "--max-font-size", "120"])

    assert arguments.min_font_size == 48
    assert arguments.max_font_size == 120


@pytest.mark.parametrize(
    ("option", "pool"),
    [
        ("--font", "@literary"),
        ("--background", "@paper"),
        ("--decoration", "@minimal"),
        ("--text-color", "@muted"),
        ("--tint", "@accents"),
    ],
)
def test_resource_overrides_accept_named_pool_references(option: str, pool: str) -> None:
    arguments = viewer._parser().parse_args([option, pool])

    assert getattr(arguments, option[2:].replace("-", "_")) == pool


@pytest.mark.parametrize("pool", ["@", "@bad name", "@@name"])
def test_resource_overrides_reject_malformed_pool_references(pool: str) -> None:
    with pytest.raises(SystemExit):
        viewer._parser().parse_args(["--font", pool])


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("--min-font-size", "0"),
        ("--min-font-size", "-1"),
        ("--min-font-size", "1.5"),
        ("--min-font-size", "nope"),
        ("--max-font-size", "0"),
        ("--max-font-size", "-1"),
        ("--max-font-size", "1.5"),
        ("--max-font-size", "nope"),
    ],
)
def test_font_size_options_reject_nonpositive_or_noninteger_values(option: str, value: str) -> None:
    with pytest.raises(SystemExit):
        viewer._parser().parse_args([option, value])


@pytest.mark.parametrize(
    ("aspect", "size"),
    [
        ("4:3", (3200, 2400)),
        ("5:3", (3840, 2304)),
        ("16:9", (3840, 2160)),
        ("16:10", (3840, 2400)),
    ],
)
def test_viewer_default_output_uses_full_design_canvas(aspect: str, size: tuple[int, int]) -> None:
    specification = viewer._output_specification(aspect, None)

    assert specification.requested_output_size == size
    assert specification.presentation_canvas_size == size


def test_viewer_resolution_preserves_declared_aspect_and_output_size() -> None:
    specification = viewer._output_specification("4:3", (1600, 1190))

    assert specification.aspect_ratio == "4:3"
    assert specification.presentation_canvas_size == (1596, 1197)
    assert specification.requested_output_size == (1600, 1190)


def test_viewer_validates_insets_for_its_selected_aspect(tmp_path: Path) -> None:
    config_path, _ = _workspace(tmp_path, with_entry=False)
    config_path.write_text(
        _CONFIG.replace(
            "presentation:\n  information_view:",
            "presentation:\n"
            "  insets:\n"
            "    left: 1650\n"
            "    right: 1650\n"
            "    top: 324\n"
            "    bottom: 324\n"
            "  information_view:",
        ),
        encoding="utf-8",
    )
    configuration = load_application_config(config_path)
    specification = ResolvedOutputSpecification("5:3", (320, 192))

    image = viewer.render_preview(configuration, ("@preview", 1), specification)

    try:
        assert image.size == (320, 192)
    finally:
        image.close()


def _aspect_sensitive_configuration(root: Path, *, global_insets: bool) -> Path:
    config_path, _ = _workspace(root)
    text = _CONFIG.replace(
        "    audience: internal\n",
        "    audience: internal\n"
        '    aspect_ratio: "4:3"\n'
        "    resolution: [320, 240]\n"
        "  - id: wide\n"
        "    type: publish\n"
        "    audience: internal\n"
        '    aspect_ratio: "16:10"\n'
        "    resolution: [320, 200]\n",
        1,
    )
    if global_insets:
        text = text.replace(
            "presentation:\n",
            "presentation:\n  insets: {left: 1600, right: 1600, top: 0, bottom: 0}\n",
        )
    else:
        _write_aspect_sensitive_decoration(root)
        text += '\ndecorations:\n  pools:\n    default: ["none"]\n    scoped: ["wide-only"]\n    nested: ["@scoped"]\n'
    config_path.write_text(text, encoding="utf-8")
    return config_path


def _write_aspect_sensitive_decoration(root: Path) -> None:
    package = root / "assets" / "decorations" / "wide-only"
    package.mkdir(parents=True)
    with Image.new("RGBA", (1, 1), (0, 0, 0, 0)) as layer:
        layer.save(package / "layer.png")
    (package / "decoration.yaml").write_text(
        "format: 1\nid: wide-only\n"
        "presentation_insets: {left: 1600, right: 1600, top: 0, bottom: 0}\n"
        "font: test-font\nbackground: none\ntintable: false\n"
        "layers:\n  - image: layer.png\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("aspect", [None, "5:3", "16:9", "16:10", "4:3"])
@pytest.mark.parametrize("global_insets", [False, True])
def test_local_viewer_loads_insets_for_only_requested_aspect(
    tmp_path: Path, aspect: str | None, global_insets: bool
) -> None:
    config = _aspect_sensitive_configuration(tmp_path, global_insets=global_insets)
    output = tmp_path / "out.png"
    arguments = dict(
        config_file=config,
        selector=("@preview", 1),
        aspect=aspect,
        resolution=(320, 200),
        output=output,
        overrides=PresentationOverrides() if global_insets else PresentationOverrides(decoration="@nested"),
    )
    if aspect == "4:3":
        with pytest.raises(viewer.ViewerError, match="configuration is invalid|no selectable candidates"):
            viewer.run_viewer(**arguments)
        assert not output.exists()
    else:
        viewer.run_viewer(**arguments)
        with Image.open(output) as image:
            assert image.size == (320, 200)


@pytest.mark.parametrize("publication", [False, True])
@pytest.mark.parametrize("geometry", [{"aspect": "invalid"}, {"resolution": (0, 200)}])
def test_programmatic_viewer_reports_invalid_output_before_loading_configuration(
    monkeypatch: pytest.MonkeyPatch, publication: bool, geometry: dict[str, object]
) -> None:
    monkeypatch.setattr(viewer, "load_application_config", lambda *args, **kwargs: pytest.fail("configuration loaded"))
    with pytest.raises(viewer.ViewerError, match="unsupported output aspect|invalid output resolution"):
        if publication:
            viewer.run_publication_viewer("unused.json", **geometry)
        else:
            viewer.run_viewer(**geometry)


@pytest.mark.parametrize("conflict", [{"aspect": "16:10"}, {"resolution": (320, 200)}, {"audience": "internal"}])
def test_programmatic_render_as_reports_conflicts_before_loading_configuration(
    monkeypatch: pytest.MonkeyPatch, conflict: dict[str, object]
) -> None:
    monkeypatch.setattr(viewer, "load_application_config", lambda *args, **kwargs: pytest.fail("configuration loaded"))
    with pytest.raises(viewer.ViewerError, match="--render-as cannot be combined"):
        viewer.run_viewer(render_as="wide", **conflict)


@pytest.mark.parametrize("global_insets", [False, True])
def test_resident_default_and_named_emulation_use_their_own_aspects(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, global_insets: bool
) -> None:
    config = _aspect_sensitive_configuration(tmp_path, global_insets=global_insets)
    if global_insets:
        with pytest.raises(ApplicationConfigurationError, match="presentation.insets"):
            load_application_config(config)
        assert any(
            record.levelno == logging.ERROR and "presentation.insets" in record.message for record in caplog.records
        )
    else:
        resident = load_application_config(config)
        assert "wide-only" not in resident.decorations
        assert resident.decoration_pools["nested"] == ()
        assert any(
            record.levelno == logging.WARNING and "presentation_insets" in record.message for record in caplog.records
        )
    for destination in ("wide", "configured-output"):
        arguments = dict(
            config_file=config,
            selector=("@preview", 1),
            render_as=destination,
            output=tmp_path / f"{destination}.png",
            overrides=PresentationOverrides() if global_insets else PresentationOverrides(decoration="wide-only"),
        )
        if destination == "configured-output":
            with pytest.raises(viewer.ViewerError, match="configuration is invalid|not registered"):
                viewer.run_viewer(**arguments)
        else:
            viewer.run_viewer(**arguments)


@pytest.mark.parametrize("global_insets", [False, True])
def test_requested_shorter_canvas_revalidates_insets_and_registration(tmp_path: Path, global_insets: bool) -> None:
    config = _aspect_sensitive_configuration(tmp_path, global_insets=global_insets)
    inset_source = config if global_insets else tmp_path / "assets" / "decorations" / "wide-only" / "decoration.yaml"
    inset_source.write_text(
        inset_source.read_text(encoding="utf-8").replace(
            "{left: 1600, right: 1600, top: 0, bottom: 0}", "{left: 0, right: 0, top: 1100, bottom: 1100}"
        ),
        encoding="utf-8",
    )
    resident = load_application_config(config)
    if not global_insets:
        assert "wide-only" in resident.decorations
    with pytest.raises(viewer.ViewerError, match="configuration is invalid|no selectable candidates"):
        viewer.run_viewer(
            config_file=config,
            aspect="16:9",
            resolution=(320, 180),
            output=tmp_path / "short.png",
            overrides=PresentationOverrides() if global_insets else PresentationOverrides(decoration="@nested"),
        )
    if not global_insets:
        shorter = load_application_config(config, presentation_aspects=("16:9",))
        taller = load_application_config(config, presentation_aspects=("4:3",))
        assert "wide-only" not in shorter.decorations
        assert shorter.decoration_pools["nested"] == ()
        assert "wide-only" in taller.decorations
        assert taller.decoration_pools["nested"] == ("wide-only",)


def test_operation_scoped_decoration_pools_preferences_and_fallback(tmp_path: Path) -> None:
    config = _aspect_sensitive_configuration(tmp_path, global_insets=False)
    entry_path = tmp_path / "content" / "entry.yaml"
    entry_path.write_text(_ENTRY + "decoration: wide-only\n", encoding="utf-8")
    wide = load_application_config(config, presentation_aspects=("16:10",))
    narrow = load_application_config(config, presentation_aspects=("4:3",))
    assert wide.decoration_pools["nested"] == ("wide-only",)
    assert narrow.decoration_pools["nested"] == ()
    assert wide.default_decorations == narrow.default_decorations == ("none",)
    for configuration, aspect, expected in ((wide, "16:10", "wide-only"), (narrow, "4:3", "none")):
        entry, quotation = viewer._select_entry(configuration, ("requested-entry", 1))
        snapshot = build_presentation_snapshot(configuration, entry, quotation, date(2026, 11, 16))
        canonical = resolve_canonical_presentation(snapshot, configuration)
        assert canonical["decoration"] == expected
        image = viewer.render_preview(
            configuration, ("requested-entry", 1), ResolvedOutputSpecification(aspect, (320, 200))
        )
        image.close()
    image = viewer.render_preview(
        wide,
        ("requested-entry", 1),
        ResolvedOutputSpecification("16:10", (320, 200)),
        overrides=PresentationOverrides(decoration="none"),
    )
    image.close()


@pytest.mark.parametrize("global_insets", [False, True])
def test_reconstruction_loads_only_requested_not_original_or_configured_aspects(
    tmp_path: Path, global_insets: bool
) -> None:
    extra = "\ndecorations:\n  pools:\n    default: [wide-only]\n    scoped: [wide-only]\n" if not global_insets else ""
    config, _, publication, _ = _completed_publication(
        tmp_path,
        configuration_text=_CONFIG + extra,
        resource_setup=None if global_insets else _write_aspect_sensitive_decoration,
        specification=ResolvedOutputSpecification("4:3" if global_insets else "16:10", (320, 200)),
    )
    text = config.read_text(encoding="utf-8").replace(
        "    audience: internal\n",
        '    audience: internal\n    aspect_ratio: "4:3"\n    resolution: [320, 240]\n',
        1,
    )
    if global_insets:
        text = text.replace(
            "presentation:\n", "presentation:\n  insets: {left: 1600, right: 1600, top: 0, bottom: 0}\n"
        )
    config.write_text(text, encoding="utf-8")
    viewer.run_publication_viewer(publication, config_file=config, resolution=(320, 200), output=tmp_path / "wide.png")
    with pytest.raises(viewer.ViewerError, match="configuration is invalid|unavailable"):
        viewer.run_publication_viewer(
            publication, config_file=config, aspect="4:3", resolution=(320, 240), output=tmp_path / "narrow.png"
        )


def test_default_entry_selects_medium_preview_and_explicit_selector_matches(tmp_path: Path) -> None:
    config_path, _ = _workspace(tmp_path, with_entry=False)
    configuration = load_application_config(config_path)
    default_arguments = viewer._parser().parse_args([])

    default_entry, default_quote = viewer._select_entry(
        configuration, default_arguments.entry or viewer._DEFAULT_SELECTOR
    )
    explicit_entry, explicit_quote = viewer._select_entry(configuration, ("@preview", 2))

    assert default_arguments.entry is None
    assert default_entry.id == explicit_entry.id == "preview"
    assert default_quote == explicit_quote
    assert default_quote.text != viewer._PREVIEW_ENTRY.quotations[0].text
    assert len(viewer._PREVIEW_ENTRY.quotations) >= 3
    assert default_entry.source
    assert default_entry.attribution


def test_normal_entry_selection_ignores_eligibility_priority_and_selects_requested_quote(tmp_path: Path) -> None:
    config_path, _ = _workspace(tmp_path)
    configuration = load_application_config(config_path)

    entry, quotation = viewer._select_entry(configuration, ("requested-entry", 2))
    omitted_entry, first_quotation = viewer._select_entry(configuration, ("requested-entry", 1))

    assert entry.id == omitted_entry.id == "requested-entry"
    assert quotation.text == "Second quotation."
    assert first_quotation.text == "First quotation."
    assert entry.priority == 100
    assert entry.eligibility[0].year == 2000


def test_entry_selection_rejects_missing_entry_and_out_of_range_quote(tmp_path: Path) -> None:
    config_path, _ = _workspace(tmp_path)
    configuration = load_application_config(config_path)

    with pytest.raises(viewer.ViewerError, match="not found"):
        viewer._select_entry(configuration, ("missing-entry", 1))
    with pytest.raises(viewer.ViewerError, match="out of range"):
        viewer._select_entry(configuration, ("requested-entry", 3))


def test_publication_reconstruction_uses_committed_content_and_resolved_choices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, content_directory, publication_path, completed = _completed_publication(
        tmp_path, stage=CompositionVisibility(quotation=True)
    )
    (content_directory / "entry.yaml").unlink()
    write_font_bundle(tmp_path / "assets" / "fonts" / "other-font", "other-font")
    config_path.write_text(_CONFIG.replace('default: ["test-font"]', 'default: ["other-font"]'))
    sentinels = {
        tmp_path / "state.json": b"state sentinel",
        tmp_path / "history.jsonl": b"history sentinel",
        tmp_path / "artifacts": b"artifact sentinel",
    }
    for path, content in sentinels.items():
        path.write_bytes(content)
    output = tmp_path / "reconstructed.png"
    captured: dict[str, object] = {}
    prepare = viewer.prepare_daily_images
    resolve_choices = preparation._resolve_presentation_choices

    def capture(snapshot, stages, configuration, specifications, **kwargs):
        captured.update(
            snapshot=snapshot,
            stages=stages,
            resolved=kwargs["canonical_presentation"],
            qr=kwargs["qr_declaration"],
            overrides=kwargs["overrides"],
        )
        return prepare(snapshot, stages, configuration, specifications, **kwargs)

    def capture_choices(*args, **kwargs):
        choices = resolve_choices(*args, **kwargs)
        captured["choices"] = choices
        return choices

    monkeypatch.setattr(viewer, "prepare_daily_images", capture)
    monkeypatch.setattr(preparation, "_resolve_presentation_choices", capture_choices)
    monkeypatch.setattr(viewer, "load_content_library", lambda *_: pytest.fail("content library was consulted"))
    monkeypatch.setattr(
        refrain.display,
        "create_display_backend",
        lambda *_args, **_kwargs: pytest.fail("a configured display backend was initialized"),
    )

    assert (
        viewer.main(
            [
                "--config",
                str(config_path),
                "--publication",
                str(publication_path),
                "--aspect",
                "4:3",
                "--resolution",
                "800",
                "600",
                "--no-qr",
                "--output",
                str(output),
            ]
        )
        == 0
    )

    snapshot = captured["snapshot"]
    assert snapshot.quotation_text == "Second quotation."
    assert snapshot.source == "A source"
    assert snapshot.attribution == "An author"
    assert captured["stages"] == (CompositionVisibility(quotation=True, source=True, attribution=True),)
    resolved = captured["resolved"]
    presentation = completed["presentation"]
    assert resolved == presentation
    assert resolved["fonts"]["bundle"] == "test-font"
    assert captured["choices"].fonts["quotation"].identifier == "test-font"
    assert resolved["background"] == "none"
    assert resolved["decoration"] == "none"
    assert resolved["colors"]["text"] == presentation["colors"]["text"]
    assert captured["qr"] is None
    assert captured["overrides"].qr_enabled is False
    assert resolved["font_size_range"] == presentation["font_size_range"]
    assert resolved["insets"] == presentation["insets"]
    with Image.open(output) as image:
        assert image.size == (800, 600)
    assert {path: path.read_bytes() for path in sentinels} == sentinels


@pytest.mark.parametrize("size", [(320, 200), (240, 320), (300, 300)])
def test_viewer_generation_and_reconstruction_use_requested_dimensions(tmp_path: Path, size: tuple[int, int]) -> None:
    config_path, _, publication_path, _ = _completed_publication(tmp_path)
    configuration = load_application_config(config_path)
    specification = viewer._output_specification("16:10", size)
    document = viewer._read_publication_metadata(publication_path)
    for image in (
        viewer.render_preview(configuration, ("@preview", 1), specification),
        viewer.render_publication(configuration, document, specification),
    ):
        try:
            assert image.size == size
        finally:
            image.close()


@pytest.mark.parametrize(
    ("source", "attribution"),
    [
        (None, None),
        ("A source", None),
        (None, "An author"),
        ("A source", "An author"),
    ],
)
def test_publication_reconstructs_only_available_literary_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str | None,
    attribution: str | None,
) -> None:
    entry_text = _ENTRY
    for field, value in (("source", source), ("attribution", attribution)):
        if value is None:
            text = "A source" if field == "source" else "An author"
            entry_text = entry_text.replace(f'{field}: "{text}"\n', "")
    config_path, _content, publication_path, _completed = _completed_publication(tmp_path, entry_text=entry_text)
    configuration = load_application_config(config_path)
    document = viewer._read_publication_metadata(publication_path)
    rendered_stages: list[tuple[CompositionVisibility, ...]] = []
    prepare = viewer.prepare_daily_images

    def capture(snapshot, stages, selected_configuration, specifications, **kwargs):
        rendered_stages.append(tuple(stages))
        return prepare(snapshot, stages, selected_configuration, specifications, **kwargs)

    monkeypatch.setattr(viewer, "prepare_daily_images", capture)
    image = viewer.render_publication(
        configuration,
        document,
        ResolvedOutputSpecification("16:10", (320, 200)),
    )
    image.close()

    assert rendered_stages == [
        (
            CompositionVisibility(
                quotation=True,
                source=source is not None,
                attribution=attribution is not None,
            ),
        )
    ]


@pytest.mark.parametrize(
    ("mutation", "diagnostic"),
    [
        (lambda document: document["publication"].update(id=None), "publication.id"),
        (lambda document: document["publication"].pop("destination_id"), "publication"),
        (lambda document: document.update(schema_version=99), "unsupported publication metadata schema version"),
        (lambda document: document["content"].update(quotation=""), "content.quotation"),
        (lambda document: document.update(audience="internal"), "scheduled form"),
        (lambda document: document.update(reconstruction={}), "scheduled form"),
    ],
)
def test_publication_input_rejects_invalid_completed_documents(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    mutation,
    diagnostic: str,
) -> None:
    config_path, _content, publication_path, completed = _completed_publication(tmp_path)
    mutation(completed)
    publication_path.write_text(json.dumps(completed), encoding="utf-8")

    assert (
        viewer.main(
            [
                "--config",
                str(config_path),
                "--publication",
                str(publication_path),
                "--output",
                str(tmp_path / "out.png"),
            ]
        )
        == 1
    )
    assert diagnostic in capsys.readouterr().err


def test_publication_input_rejects_checkpoints_and_transient_documents(tmp_path: Path) -> None:
    config_path, _content, publication_path, completed = _completed_publication(tmp_path)
    checkpoint = {key: value for key, value in completed.items() if key != "publication"}
    for candidate in (checkpoint, {key: value for key, value in checkpoint.items() if key != "presentation"}):
        publication_path.write_text(json.dumps(candidate), encoding="utf-8")
        with pytest.raises(viewer.ViewerError, match="scheduled form"):
            viewer._read_publication_metadata(publication_path)

    transient = finalize_publication_metadata(
        None,
        publication_type="transient",
        publication_id="transient-publication",
        published_at=datetime(2026, 11, 16, 6, 0, tzinfo=timezone.utc),
        destination_id="test-destination",
        output_specification=ResolvedOutputSpecification("16:10", (320, 200)),
    )
    publication_path.write_text(
        serialize_publication_metadata(transient, stage="transient"),
        encoding="utf-8",
    )
    with pytest.raises(viewer.ViewerError, match="scheduled form"):
        viewer._read_publication_metadata(publication_path)


@pytest.mark.parametrize("contents", [b"{", b"\xff\xfe", b'{"a": "\\ud800"}'])
def test_publication_input_rejects_malformed_json_and_unicode(tmp_path: Path, contents: bytes) -> None:
    path = tmp_path / "publication.json"
    path.write_bytes(contents)

    with pytest.raises(viewer.ViewerError, match="invalid publication metadata"):
        viewer._read_publication_metadata(path)


def test_publication_input_reports_missing_and_unreadable_files(tmp_path: Path) -> None:
    with pytest.raises(viewer.ViewerError, match="cannot read publication metadata"):
        viewer._read_publication_metadata(tmp_path / "missing.json")
    directory = tmp_path / "directory.json"
    directory.mkdir()
    with pytest.raises(viewer.ViewerError, match="cannot read publication metadata"):
        viewer._read_publication_metadata(directory)


def test_publication_input_rejects_oversized_documents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "publication.json"
    path.write_bytes(b"12345")
    monkeypatch.setattr(viewer, "_MAX_PUBLICATION_METADATA_BYTES", 4)

    with pytest.raises(viewer.ViewerError, match="exceeds the 4-byte input limit"):
        viewer._read_publication_metadata(path)


def test_publication_input_rejects_deep_invalid_json(tmp_path: Path) -> None:
    path = tmp_path / "publication.json"
    nested = b"[" * 10000 + b"0" + b"]" * 10000
    path.write_bytes(b'{"schema_version":1,"publication":' + nested + b"}")

    with pytest.raises(viewer.ViewerError, match="invalid publication metadata"):
        viewer._read_publication_metadata(path)


def test_publication_input_converts_parser_recursion_to_cli_error(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "publication.json"
    path.write_text("{}", encoding="utf-8")

    def recursive_parser(*args, **kwargs):
        raise RecursionError("controlled parser recursion")

    monkeypatch.setattr(publication_metadata.json, "loads", recursive_parser)
    with pytest.raises(viewer.ViewerError, match="invalid publication metadata JSON: controlled parser recursion"):
        viewer._read_publication_metadata(path)


@pytest.mark.parametrize(
    "conflict",
    [
        ["--entry", "requested-entry"],
        ["--image", "image.png"],
        ["--push", "window"],
        ["--render-as", "window"],
        ["--list-destinations"],
        ["--audience", "internal"],
        ["--qr-external", "payload"],
        ["--qr-internal", "payload"],
    ],
)
def test_publication_mode_rejects_incompatible_viewer_modes(
    conflict: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as error:
        viewer.main(["--publication", "publication.json", *conflict])

    assert error.value.code == 2
    assert "--publication is mutually exclusive" in capsys.readouterr().err


def test_publication_mode_reports_unavailable_published_resources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path, _content, publication_path, completed = _completed_publication(tmp_path)
    completed["presentation"]["fonts"]["bundle"] = "missing-font"
    publication_path.write_text(json.dumps(completed), encoding="utf-8")

    assert (
        viewer.main(
            [
                "--config",
                str(config_path),
                "--publication",
                str(publication_path),
                "--output",
                str(tmp_path / "out.png"),
            ]
        )
        == 1
    )
    assert "explicit font 'missing-font' is not registered" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("mutation", "diagnostic"),
    [
        (
            lambda reconstruction: reconstruction.update(background="missing-background"),
            "published background 'missing-background' is unavailable",
        ),
        (
            lambda reconstruction: reconstruction.update(decoration="missing-decoration"),
            "published decoration 'missing-decoration' is unavailable",
        ),
        (
            lambda reconstruction: reconstruction["colors"].update(text="missing-color"),
            "published text color 'missing-color' is unavailable",
        ),
        (
            lambda reconstruction: reconstruction["colors"].update(decoration="missing-color"),
            "published decoration tint color 'missing-color' is unavailable",
        ),
        (
            lambda reconstruction: reconstruction["fonts"]["faces"].update(quotation="missing-face"),
            "explicit quotation face 'missing-face' is unavailable",
        ),
    ],
)
def test_publication_reconstruction_fails_for_unavailable_resolved_choices(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    mutation,
    diagnostic: str,
) -> None:
    def register_tintable_decoration(root: Path) -> None:
        decoration = root / "assets" / "decorations" / "test-frame"
        decoration.mkdir(parents=True)
        with Image.new("RGBA", (4, 4), (0, 0, 0, 0)) as layer:
            layer.save(decoration / "frame.png")
        (decoration / "decoration.yaml").write_text(
            "format: 1\nid: test-frame\nlayers:\n  - image: frame.png\n    method: contain\n",
            encoding="utf-8",
        )

    tint_test = "decoration tint color" in diagnostic
    config_path, _content, publication_path, completed = _completed_publication(
        tmp_path,
        overrides=PresentationOverrides(decoration="test-frame") if tint_test else None,
        resource_setup=register_tintable_decoration if tint_test else None,
    )
    mutation(completed["presentation"])
    publication_path.write_text(json.dumps(completed), encoding="utf-8")

    assert (
        viewer.main(
            [
                "--config",
                str(config_path),
                "--publication",
                str(publication_path),
                "--resolution",
                "320",
                "200",
                "--output",
                str(tmp_path / "out.png"),
            ]
        )
        == 1
    )
    assert diagnostic in capsys.readouterr().err


def test_explicit_viewer_overrides_take_precedence_over_only_the_published_values_they_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, _content, publication_path, completed = _completed_publication(tmp_path)
    reconstruction = completed["presentation"]
    reconstruction["fonts"]["bundle"] = "missing-font"
    reconstruction["fonts"]["faces"] = {
        "quotation": "missing-face",
        "source": "missing-face",
        "attribution": "missing-face",
    }
    reconstruction["background"] = "missing-background"
    reconstruction["decoration"] = "missing-decoration"
    reconstruction["colors"] = {"text": "missing-text", "decoration": "missing-tint"}
    publication_path.write_text(json.dumps(completed), encoding="utf-8")
    choices: list[object] = []
    resolve_choices = preparation._resolve_presentation_choices

    def capture_choices(*args, **kwargs):
        selected = resolve_choices(*args, **kwargs)
        choices.append(selected)
        return selected

    monkeypatch.setattr(preparation, "_resolve_presentation_choices", capture_choices)

    assert (
        viewer.main(
            [
                "--config",
                str(config_path),
                "--publication",
                str(publication_path),
                "--font",
                "test-font",
                "--quotation-face",
                "regular",
                "--source-face",
                "regular",
                "--attribution-face",
                "regular",
                "--background",
                "none",
                "--decoration",
                "none",
                "--text-color",
                "black",
                "--tint",
                "black",
                "--style",
                "left-aligned",
                "--no-qr",
                "--min-font-size",
                "32",
                "--max-font-size",
                "90",
                "--resolution",
                "320",
                "200",
                "--output",
                str(tmp_path / "overridden.png"),
            ]
        )
        == 0
    )

    selected = choices[0]
    assert selected.fonts["quotation"].identifier == "test-font"
    assert selected.background_identifier == "none"
    assert selected.decoration_identifier == "none"
    assert selected.text_color_identifier == "black"
    assert selected.presentation_style == "left-aligned"
    assert selected.qr_enabled is False


def test_publication_default_geometry_uses_full_16_by_10_design_canvas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, _content, publication_path, _completed = _completed_publication(tmp_path)
    captured: dict[str, object] = {}
    windows: list[tuple[int, int]] = []

    def render(_configuration, _document, specification, **_kwargs):
        captured["specification"] = specification
        return Image.new("RGB", (20, 10))

    monkeypatch.setattr(viewer, "render_publication", render)
    monkeypatch.setattr(viewer, "show_preview_window", lambda image: windows.append(image.size))

    assert viewer.main(["--config", str(config_path), "--publication", str(publication_path)]) == 0

    assert captured["specification"] == ResolvedOutputSpecification("16:10", (3840, 2400))
    assert windows == [(20, 10)]


def test_publication_rechecks_qr_viability_instead_of_reusing_original_availability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, _content, _publication_path, completed = _completed_publication(
        tmp_path,
        specification=ResolvedOutputSpecification("16:10", (1600, 1000)),
        qr={"visibility": ["internal"], "payload": "original payload"},
    )
    assert completed["content"]["qr"] == [{"visibility": ["internal"], "payload": "original payload"}]
    configuration = load_application_config(config_path)
    resolve = preparation.resolve_qr_placement
    placements = []

    def capture_placement(*args, **kwargs):
        placement = resolve(*args, **kwargs)
        placements.append(placement)
        return placement

    monkeypatch.setattr(preparation, "resolve_qr_placement", capture_placement)
    image = viewer.render_publication(
        configuration,
        completed,
        ResolvedOutputSpecification("16:10", (1600, 1000)),
    )
    image.close()

    assert len(placements) == 1


def test_publication_reconstruction_uses_recorded_qr_without_current_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    qr = {"visibility": ["internal"], "payload": "original payload"}
    config_path, _content, _publication_path, completed = _completed_publication(
        tmp_path, specification=ResolvedOutputSpecification("16:10", (1600, 1000)), qr=qr
    )
    configuration = load_application_config(config_path)
    captured: dict[str, object] = {}
    prepare = viewer.prepare_daily_images

    def capture(*args, **kwargs):
        captured["qr"] = kwargs["qr_declaration"]
        captured["overrides"] = kwargs["overrides"]
        return prepare(*args, **kwargs)

    monkeypatch.setattr(viewer, "prepare_daily_images", capture)
    image = viewer.render_publication(
        configuration,
        completed,
        ResolvedOutputSpecification("16:10", (320, 200)),
        overrides=PresentationOverrides(qr_enabled=False),
    )
    image.close()
    assert captured["qr"] == qr
    assert captured["overrides"].qr_enabled is False
    assert completed["content"]["qr"] == [qr]


def test_publication_preserves_registered_background_decoration_and_insets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def register_resources(root: Path) -> None:
        backgrounds = root / "assets" / "backgrounds"
        backgrounds.mkdir(parents=True)
        with Image.new("RGB", (4, 4), (240, 230, 220)) as background:
            background.save(backgrounds / "test-paper.png")
        decoration = root / "assets" / "decorations" / "test-frame"
        decoration.mkdir(parents=True)
        with Image.new("RGBA", (4, 4), (0, 0, 0, 0)) as layer:
            layer.save(decoration / "frame.png")
        (decoration / "decoration.yaml").write_text(
            "format: 1\n"
            "id: test-frame\n"
            "presentation_insets:\n"
            "  left: 120\n"
            "  right: 121\n"
            "  top: 122\n"
            "  bottom: 123\n"
            "tintable: false\n"
            "layers:\n"
            "  - image: frame.png\n"
            "    method: contain\n",
            encoding="utf-8",
        )

    config_text = _CONFIG + (
        'backgrounds:\n  pools:\n    default: ["none"]\ndecorations:\n  pools:\n    default: ["none"]\n'
    )
    config_path, _content, _publication_path, completed = _completed_publication(
        tmp_path,
        configuration_text=config_text,
        overrides=PresentationOverrides(background="test-paper", decoration="test-frame"),
        resource_setup=register_resources,
    )
    configuration = load_application_config(config_path)
    selected_choices: list[object] = []
    resolve_choices = preparation._resolve_presentation_choices

    def capture_choices(*args, **kwargs):
        selected = resolve_choices(*args, **kwargs)
        selected_choices.append(selected)
        return selected

    monkeypatch.setattr(preparation, "_resolve_presentation_choices", capture_choices)
    image = viewer.render_publication(
        configuration,
        completed,
        ResolvedOutputSpecification("16:10", (640, 400)),
    )
    image.close()

    reconstruction = completed["presentation"]
    selected = selected_choices[0]
    assert reconstruction["background"] == selected.background_identifier == "test-paper"
    assert reconstruction["decoration"] == selected.decoration_identifier == "test-frame"
    assert reconstruction["insets"] == {"left": 120, "right": 121, "top": 122, "bottom": 123}
    assert selected.decoration_tint is None


def test_publication_preserves_each_resolved_font_face(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def add_faces(root: Path) -> None:
        manifest = root / "assets" / "fonts" / "test-font" / "font.yaml"
        manifest.write_text(
            "format: 1\nid: test-font\nfaces:\n  regular: Regular.ttf\n  italic: Regular.ttf\n  bold: Regular.ttf\n",
            encoding="utf-8",
        )

    config_path, _content, _publication_path, completed = _completed_publication(
        tmp_path,
        overrides=PresentationOverrides(font_faces={"quotation": "italic", "source": "bold"}),
        resource_setup=add_faces,
    )
    configuration = load_application_config(config_path)
    selected_choices: list[object] = []
    resolve_choices = preparation._resolve_presentation_choices

    def capture_choices(*args, **kwargs):
        selected = resolve_choices(*args, **kwargs)
        selected_choices.append(selected)
        return selected

    monkeypatch.setattr(preparation, "_resolve_presentation_choices", capture_choices)
    image = viewer.render_publication(
        configuration,
        completed,
        ResolvedOutputSpecification("16:10", (320, 200)),
    )
    image.close()

    assert completed["presentation"]["fonts"]["faces"] == {
        "quotation": "italic",
        "source": "bold",
        "attribution": "regular",
    }
    fonts = selected_choices[0].fonts
    assert fonts["quotation"].identifier == "test-font:italic"
    assert fonts["source"].identifier == "test-font:bold"
    assert fonts["attribution"].identifier == "test-font"


def test_publication_reconstruction_pixels_match_fully_revealed_preparation(
    tmp_path: Path,
) -> None:
    config_path, _content, publication_path, _completed = _completed_publication(
        tmp_path,
        stage=CompositionVisibility(quotation=True),
    )
    configuration = load_application_config(config_path)
    entry, quotation = viewer._select_entry(configuration, ("requested-entry", 2))
    snapshot = build_presentation_snapshot(configuration, entry, quotation, date(2026, 11, 16))
    document = viewer._read_publication_metadata(publication_path)
    reconstruction_snapshot = viewer._publication_render_inputs(document)
    specification = ResolvedOutputSpecification("16:10", (320, 200))
    prepared = prepare_daily_images(
        snapshot,
        (CompositionVisibility(quotation=True, source=True, attribution=True),),
        configuration,
        (specification,),
        canonical_presentation=document["presentation"],
        qr_declaration=next(iter(document["content"]["qr"]), None),
        strict_published_presentation=True,
    )
    reconstructed = viewer.render_publication(configuration, document, specification)
    try:
        expected = prepared[specification][0]
        assert reconstruction_snapshot.quotation_text == snapshot.quotation_text
        assert expected.mode == reconstructed.mode
        assert expected.size == reconstructed.size
        assert expected.tobytes() == reconstructed.tobytes()
    finally:
        reconstructed.close()
        for images in prepared.values():
            for image in images:
                image.close()


def test_publication_actions_remain_opaque_and_are_never_executed(tmp_path: Path) -> None:
    action_target = tmp_path / "must-not-be-created"
    payload = json.dumps(str(action_target))
    entry_text = _ENTRY.replace(
        "priority: 100",
        f"actions:\n  - type: file-operation\n    visibility: [internal]\n    payload: {payload}\npriority: 100",
    )
    config_path, _content, publication_path, completed = _completed_publication(tmp_path, entry_text=entry_text)

    assert completed["content"]["actions"][0]["payload"] == str(action_target)
    assert (
        viewer.main(
            [
                "--config",
                str(config_path),
                "--publication",
                str(publication_path),
                "--resolution",
                "320",
                "200",
                "--output",
                str(tmp_path / "out.png"),
            ]
        )
        == 0
    )
    assert not action_target.exists()


def test_png_export_uses_shared_presentation_without_persistence_or_backend_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _ = _workspace(tmp_path)
    sentinels = {
        tmp_path / "state.json": b"state sentinel",
        tmp_path / "history.jsonl": b"history sentinel",
        tmp_path / "artifacts": b"artifact sentinel",
    }
    for path, content in sentinels.items():
        path.write_bytes(content)
    output = tmp_path / "entry.png"
    captured: dict[str, object] = {}
    prepare = viewer.prepare_daily_images

    def capture_preparation(snapshot, stages, configuration, specifications, **kwargs):
        captured["snapshot"] = snapshot
        captured["stages"] = stages
        captured["specifications"] = specifications
        return prepare(snapshot, stages, configuration, specifications, **kwargs)

    def unexpected_backend(*_args, **_kwargs):
        pytest.fail("the viewer must not initialize a configured display backend")

    monkeypatch.setattr(viewer, "prepare_daily_images", capture_preparation)
    monkeypatch.setattr(refrain.display, "create_display_backend", unexpected_backend)

    assert (
        viewer.main(
            [
                "--config",
                str(config),
                "--entry",
                "requested-entry:2",
                "--min-font-size",
                "36",
                "--max-font-size",
                "90",
                "--resolution",
                "320",
                "200",
                "--output",
                str(output),
            ]
        )
        == 0
    )

    with Image.open(output) as image:
        assert image.format == "PNG"
        assert image.size == (320, 200)
    assert captured["snapshot"].quotation_text == "Second quotation."
    assert captured["stages"][-1].source is True
    assert captured["stages"][-1].attribution is True
    assert captured["specifications"][0].aspect_ratio == "16:10"
    assert {path: path.read_bytes() for path in sentinels} == sentinels


@pytest.mark.parametrize(
    ("extra_arguments", "expected_window", "expected_output"),
    [
        ([], True, False),
        (["--output"], False, True),
        (["--window"], True, False),
        (["--output", "--window"], True, True),
    ],
)
def test_output_flags_select_window_and_png_destinations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_arguments: list[str],
    expected_window: bool,
    expected_output: bool,
) -> None:
    config, _ = _workspace(tmp_path, with_entry=False)
    output = tmp_path / "preview.png"
    output_arguments = ["--output", str(output)] if "--output" in extra_arguments else []
    arguments = ["--config", str(config), "--resolution", "320", "200"]
    arguments.extend(output_arguments)
    arguments.extend(argument for argument in extra_arguments if argument != "--output")
    rendered = Image.new("RGB", (320, 200), (10, 20, 30))
    windows: list[tuple[int, int]] = []

    monkeypatch.setattr(viewer, "render_preview", lambda *_args, **_kwargs: rendered.copy())
    monkeypatch.setattr(viewer, "show_preview_window", lambda image: windows.append(image.size))

    assert viewer.main(arguments) == 0
    assert bool(windows) is expected_window
    assert output.exists() is expected_output
    if expected_output:
        assert output.stat().st_size > 0
    rendered.close()


def test_render_as_uses_configured_geometry_and_exports_without_backend_or_runtime_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _ = _workspace(tmp_path, with_entry=False)
    sentinels = {
        tmp_path / "state.json": b"state sentinel",
        tmp_path / "history.jsonl": b"history sentinel",
        tmp_path / "artifacts": b"artifact sentinel",
    }
    for path, content in sentinels.items():
        path.write_bytes(content)
    config.write_text(
        _CONFIG.replace(
            "  - id: configured-output\n    type: publish\n    audience: internal\n",
            "  - id: window\n    type: window\n    audience: internal\n"
            '    aspect_ratio: "4:3"\n    resolution: [320, 240]\n',
        ),
        encoding="utf-8",
    )
    output = tmp_path / "destination.png"
    captured: dict[str, object] = {}
    windows: list[tuple[tuple[int, int], tuple[int, int, int]]] = []

    def capture_render(_configuration, _selector, specification, **kwargs):
        captured["specification"] = specification
        captured["destination_type"] = kwargs["destination_type"]
        return Image.new("RGB", specification.requested_output_size, (10, 20, 30))

    monkeypatch.setattr(viewer, "render_preview", capture_render)
    monkeypatch.setattr(
        viewer,
        "show_preview_window",
        lambda image: windows.append((image.size, image.getpixel((0, 0)))),
    )
    monkeypatch.setattr(
        refrain.display,
        "create_display_backend",
        lambda *_args, **_kwargs: pytest.fail("configured backends must not be constructed"),
    )
    monkeypatch.setattr(viewer, "RuntimeControlClient", lambda *_args, **_kwargs: pytest.fail("runtime was accessed"))
    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: pytest.fail("runtime paths were resolved"))

    assert viewer.main(["--config", str(config), "--render-as", "window", "--output", str(output), "--window"]) == 0

    assert captured["specification"] == ResolvedOutputSpecification("4:3", (320, 240))
    assert captured["destination_type"] == "window"
    assert windows == [((320, 240), (10, 20, 30))]
    with Image.open(output) as image:
        assert image.size == (320, 240)
        assert image.getpixel((0, 0)) == (10, 20, 30)
    assert {path: path.read_bytes() for path in sentinels} == sentinels


def test_render_destination_lookup_uses_configured_destination_identifier(tmp_path: Path) -> None:
    config, _ = _workspace(tmp_path, with_entry=False)
    configuration = load_application_config(config)

    backend_type, specification, audience = viewer._resolve_render_destination(configuration, "configured-output")

    assert backend_type == "publish"
    assert specification == ResolvedOutputSpecification("16:10", (3840, 2400))
    assert audience == "internal"


def test_render_as_waveshare_exports_processed_pixels_without_hardware(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _ = _workspace(tmp_path, with_entry=False)
    config.write_text(
        _CONFIG.replace(
            "  - id: configured-output\n    type: publish\n    audience: internal\n",
            "  - id: configured-output\n    type: waveshare-13in3-e\n    audience: internal\n",
        ),
        encoding="utf-8",
    )
    output = tmp_path / "waveshare.png"
    windows: list[tuple[int, int, int]] = []

    def render_variants(_configuration, _selector, specifications, **_kwargs):
        specification = specifications[0]
        return {specification: Image.new("RGB", specification.requested_output_size, (255, 128, 0))}

    monkeypatch.setattr(viewer, "render_preview_variants", render_variants)
    monkeypatch.setattr(viewer, "show_preview_window", lambda image: windows.append(image.getpixel((0, 0))))
    monkeypatch.setattr(
        refrain.display,
        "create_display_backend",
        lambda *_args, **_kwargs: pytest.fail("configured backends must not be constructed"),
    )
    monkeypatch.setattr(viewer, "RuntimeControlClient", lambda *_args, **_kwargs: pytest.fail("runtime was accessed"))
    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: pytest.fail("runtime paths were resolved"))

    assert (
        viewer.main(
            [
                "--config",
                str(config),
                "--render-as",
                "configured-output",
                "--output",
                str(output),
                "--window",
            ]
        )
        == 0
    )

    with Image.open(output) as image:
        assert image.mode == "P"
        assert image.size == (1600, 1200)
        with image.convert("RGB") as visual_image:
            assert visual_image.getpixel((0, 0)) == (255, 255, 0)
    assert windows == [2]


def test_render_as_rejects_unknown_configured_destination(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _ = _workspace(tmp_path, with_entry=False)
    monkeypatch.setattr(viewer, "render_preview", lambda *_args, **_kwargs: pytest.fail("rendering was started"))

    assert viewer.main(["--config", str(config), "--render-as", "missing", "--output", "preview.png"]) == 1
    assert "destination 'missing' is not configured" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("arguments", "diagnostic"),
    [
        (["--render-as", "window", "--aspect", "4:3"], "--render-as cannot be combined with --aspect"),
        (["--render-as", "window", "--resolution", "320", "240"], "--render-as cannot be combined with --resolution"),
        (["--render-as", "window", "--push", "window"], "--push is mutually exclusive with --render-as"),
        (["--render-as", "window", "--image", "finished.png"], "--render-as"),
        (["--render-as", "window", "--list-destinations"], "--render-as"),
    ],
)
def test_render_as_rejects_geometry_and_standalone_mode_conflicts(
    arguments: list[str], diagnostic: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(viewer, "_run_push", lambda *_args, **_kwargs: pytest.fail("push was dispatched"))
    monkeypatch.setattr(viewer, "_run_destination_discovery", lambda: pytest.fail("discovery was dispatched"))

    with pytest.raises(SystemExit) as error:
        viewer.main(arguments)

    assert error.value.code == 2
    assert diagnostic in capsys.readouterr().err


def test_desktop_fit_scales_a_copy_without_changing_the_output_image() -> None:
    output = Image.new("RGB", (320, 200), (10, 20, 30))

    desktop = viewer._fit_preview_image(output, (100, 100))

    assert desktop.size == (100, 62)
    assert output.size == (320, 200)
    assert output.getpixel((0, 0)) == (10, 20, 30)
    desktop.close()
    output.close()


def test_desktop_fit_converts_palette_preview_to_rgb_without_changing_indexed_output() -> None:
    output = Image.new("P", (4, 2))
    output.putpalette([0, 0, 0, 255, 255, 0] + [0] * 762)
    output.putdata([1] * 8)

    desktop = viewer._fit_preview_image(output, (2, 2))

    assert desktop.mode == "RGB"
    assert desktop.getpixel((0, 0)) == (255, 255, 0)
    assert output.mode == "P"
    assert output.getpixel((0, 0)) == 1
    desktop.close()
    output.close()


def test_finished_png_local_inspection_avoids_configuration_and_closes_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_path = tmp_path / "finished.png"
    source = Image.new("RGB", (32, 24), (10, 20, 30))
    source.save(source_path)
    source.close()
    loaded_images = []
    load_finished_image = viewer._load_finished_image

    def load_image(path):
        image = load_finished_image(path)
        loaded_images.append(image)
        return image

    def show(image):
        assert image.size == (32, 24)
        assert image.mode == "RGB"
        assert image.getpixel((0, 0)) == (10, 20, 30)

    monkeypatch.setattr(viewer, "_load_finished_image", load_image)
    monkeypatch.setattr(viewer, "show_preview_window", show)
    monkeypatch.setattr(viewer, "load_application_config", lambda *_: pytest.fail("configuration loaded"))
    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: pytest.fail("application paths resolved"))

    assert viewer.main(["--image", str(source_path), "--window"]) == 0

    _assert_image_closed(loaded_images[0])
    with Image.open(source_path) as original:
        assert original.size == (32, 24)
        assert original.getpixel((0, 0)) == (10, 20, 30)


@pytest.mark.parametrize("size", [(3841, 1), (1, 2401), (3840, 2401)])
def test_finished_png_rejects_oversized_dimensions_before_decoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    path = tmp_path / "oversized.png"
    with Image.new("RGB", size) as image:
        image.save(path)
    monkeypatch.setattr(Image.Image, "load", lambda self: pytest.fail("oversized raster was decoded"))

    with pytest.raises(viewer.ViewerError, match="dimensions"):
        viewer._load_finished_image(path)


@pytest.mark.parametrize(
    ("kind", "diagnostic"),
    [
        ("missing", "cannot read finished PNG"),
        ("jpeg", "must be a PNG"),
        ("rgba", "must use RGB mode"),
        ("palette", "must use RGB mode"),
        ("animated", "exactly one frame"),
        ("corrupt", "cannot read finished PNG"),
    ],
)
def test_finished_png_validation_rejects_unsupported_inputs(tmp_path: Path, kind: str, diagnostic: str) -> None:
    path = tmp_path / "source.png"
    if kind == "missing":
        path = tmp_path / "missing.png"
    elif kind == "jpeg":
        Image.new("RGB", (8, 6)).save(path, format="JPEG")
    elif kind == "rgba":
        Image.new("RGBA", (8, 6)).save(path, format="PNG")
    elif kind == "palette":
        Image.new("P", (8, 6)).save(path, format="PNG")
    elif kind == "animated":
        first = Image.new("RGB", (8, 6), "red")
        second = Image.new("RGB", (8, 6), "blue")
        first.save(path, format="PNG", save_all=True, append_images=[second])
        first.close()
        second.close()
    elif kind == "corrupt":
        valid = Image.new("RGB", (8, 6))
        valid.save(path, format="PNG")
        valid.close()
        path.write_bytes(path.read_bytes()[:-20])

    with pytest.raises(viewer.ViewerError, match=diagnostic):
        viewer._load_finished_image(path)


@pytest.mark.parametrize("removed", [1, 4])
@pytest.mark.parametrize("push", [False, True])
def test_finished_png_rejects_incomplete_terminal_checksum_before_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], removed: int, push: bool
) -> None:
    path = tmp_path / "finished.png"
    with Image.new("RGB", (8, 6), (10, 20, 30)) as image:
        image.putpixel((3, 2), (40, 50, 60))
        image.save(path)
    with viewer._load_finished_image(path) as image:
        assert image.getpixel((0, 0)) == (10, 20, 30)
        assert image.getpixel((3, 2)) == (40, 50, 60)
    path.write_bytes(path.read_bytes()[:-removed])

    class Client:
        def __init__(self, _metadata_path: Path) -> None:
            pass

        def discover(self):
            return (_push_destination("screen", ResolvedOutputSpecification("4:3", (8, 6))),)

        def publish_transient(self, *_args, **_kwargs):
            pytest.fail("invalid image was published")

    monkeypatch.setattr(viewer, "show_preview_window", lambda *_: pytest.fail("invalid image was displayed"))
    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: SimpleNamespace(control_metadata_file=path))
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    arguments = ["--image", str(path), "--push", "screen"] if push else ["--image", str(path), "--window"]

    assert viewer.main(arguments) == 1
    diagnostic = capsys.readouterr().err
    assert repr(str(path)) in diagnostic
    assert "finished PNG" in diagnostic


@pytest.mark.parametrize(
    "end_chunk", [b"\x00\x00\x00\x00IEND\x00\x00\x00\x00", b"\x00\x00\x00\x01IENDx\x00\x00\x00\x00"]
)
def test_finished_png_rejects_invalid_terminal_chunk(tmp_path: Path, end_chunk: bytes) -> None:
    path = tmp_path / "finished.png"
    with Image.new("RGB", (8, 6)) as image:
        image.save(path)
    path.write_bytes(path.read_bytes()[:-12] + end_chunk)

    with pytest.raises(viewer.ViewerError, match="finished PNG"):
        viewer._load_finished_image(path)


def test_finished_png_rejects_16_bit_rgb_that_pillow_would_reduce(tmp_path: Path) -> None:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    scanline = b"\x00" + struct.pack(">HHH", 0x1234, 0x5678, 0x9ABC)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 16, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(scanline))
        + chunk(b"IEND", b"")
    )
    path = tmp_path / "16-bit-rgb.png"
    path.write_bytes(png)

    with Image.open(path) as source:
        assert source.mode == "RGB"
        assert source.getpixel((0, 0)) == (18, 86, 154)

    with pytest.raises(viewer.ViewerError, match="8-bit RGB"):
        viewer._load_finished_image(path)


def test_finished_png_window_failure_is_actionable_and_closes_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source_path = tmp_path / "finished.png"
    Image.new("RGB", (32, 24)).save(source_path)
    loaded_images = []
    load_image = viewer._load_finished_image

    def track_image(path):
        image = load_image(path)
        loaded_images.append(image)
        return image

    monkeypatch.setattr(viewer, "_load_finished_image", track_image)

    def unavailable(_image):
        raise viewer.ViewerError("window display is unavailable")

    monkeypatch.setattr(viewer, "show_preview_window", unavailable)

    assert viewer.main(["--image", str(source_path)]) == 1
    assert "window display is unavailable" in capsys.readouterr().err
    _assert_image_closed(loaded_images[0])


def test_png_write_failure_returns_actionable_cli_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = _workspace(tmp_path, with_entry=False)
    output_directory = tmp_path / "output-directory"
    output_directory.mkdir()
    monkeypatch.setattr(viewer, "render_preview", lambda *_args, **_kwargs: Image.new("RGB", (320, 200)))

    assert viewer.main(["--config", str(config), "--output", str(output_directory)]) == 1
    assert "cannot write PNG output" in capsys.readouterr().err


def test_unavailable_window_returns_actionable_cli_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = _workspace(tmp_path, with_entry=False)
    monkeypatch.setattr(viewer, "render_preview", lambda *_args, **_kwargs: Image.new("RGB", (320, 200)))

    def unavailable(_image):
        raise viewer.ViewerError("window display is unavailable; start a graphical desktop session")

    monkeypatch.setattr(viewer, "show_preview_window", unavailable)

    assert viewer.main(["--config", str(config)]) == 1
    assert "window display is unavailable" in capsys.readouterr().err


def test_missing_configuration_returns_actionable_cli_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert viewer.main(["--config", str(tmp_path / "missing.yaml"), "--output", str(tmp_path / "out.png")]) == 1
    assert "configuration file does not exist" in capsys.readouterr().err


def test_invalid_configuration_returns_nonzero_cli_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "invalid.yaml"
    config.write_text("not: [valid", encoding="utf-8")

    assert viewer.main(["--config", str(config), "--output", str(tmp_path / "out.png")]) == 1
    assert "configuration is invalid" in capsys.readouterr().err


def test_viewer_passes_typed_overrides_to_shared_preparation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, _ = _workspace(tmp_path, with_entry=False)
    configuration = load_application_config(config)
    overrides = PresentationOverrides(font="test-font", style="left-aligned", qr_enabled=False)
    captured: dict[str, object] = {}

    def capture_preparation(_snapshot, _stages, _configuration, specifications, **kwargs):
        captured.update(kwargs)
        return {specifications[0]: (Image.new("RGB", (10, 10)),)}

    monkeypatch.setattr(viewer, "prepare_daily_images", capture_preparation)

    image = viewer.render_preview(
        configuration,
        ("@preview", 2),
        viewer._output_specification("16:10", (320, 200)),
        overrides=overrides,
    )
    try:
        assert captured["overrides"] == overrides
        assert captured["on_presentation_image"] is None
    finally:
        image.close()


def test_main_builds_font_size_overrides_from_cli_options(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(viewer, "run_viewer", lambda **kwargs: captured.update(kwargs))

    assert viewer.main(["--min-font-size", "48", "--max-font-size", "120"]) == 0

    overrides = captured["overrides"]
    assert isinstance(overrides, PresentationOverrides)
    assert overrides.min_font_size == 48
    assert overrides.max_font_size == 120


def test_alternate_config_remains_beneath_explicit_viewer_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, _ = _workspace(tmp_path, with_entry=False)
    config_path.write_text(
        _CONFIG.replace(
            "  min_font_size: 28\n  max_font_size: 100",
            "  min_font_size: 36\n  max_font_size: 140",
        )
    )
    bounds: list[tuple[int, int]] = []
    layout = preparation.layout_composition

    def capture(*args, **kwargs):
        bounds.append((args[4], args[5]))
        return layout(*args, **kwargs)

    monkeypatch.setattr(preparation, "layout_composition", capture)

    assert (
        viewer.main(
            [
                "--config",
                str(config_path),
                "--entry",
                "@preview:1",
                "--min-font-size",
                "48",
                "--resolution",
                "320",
                "200",
                "--output",
                str(tmp_path / "preview.png"),
            ]
        )
        == 0
    )
    assert bounds == [(4, 12)]


@pytest.mark.parametrize(
    ("configured_minimum", "configured_maximum", "overrides", "expected_design_bounds"),
    [
        (28, 100, PresentationOverrides(min_font_size=48), (48, 100)),
        (28, 100, PresentationOverrides(max_font_size=120), (28, 120)),
        (28, 100, PresentationOverrides(), (28, 100)),
        (28, 100, PresentationOverrides(min_font_size=60, max_font_size=80), (60, 80)),
        (36, 140, PresentationOverrides(min_font_size=48), (48, 140)),
    ],
)
def test_font_size_overrides_precede_each_selected_configuration_bound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured_minimum: int,
    configured_maximum: int,
    overrides: PresentationOverrides,
    expected_design_bounds: tuple[int, int],
) -> None:
    config_path, _ = _workspace(tmp_path, with_entry=False)
    config_path.write_text(
        _CONFIG.replace(
            "  min_font_size: 28\n  max_font_size: 100",
            f"  min_font_size: {configured_minimum}\n  max_font_size: {configured_maximum}",
        ),
        encoding="utf-8",
    )
    configuration = load_application_config(config_path)
    specification = viewer._output_specification("16:10", (320, 200))

    bounds = _capture_rendered_bounds(monkeypatch, configuration, ("@preview", 1), specification, overrides)

    assert bounds == tuple(max(1, preparation.round_half_up(value * 320, 3840)) for value in expected_design_bounds)


@pytest.mark.parametrize(
    ("arguments", "configured_minimum", "configured_maximum"),
    [
        (["--min-font-size", "120"], 28, 100),
        (["--max-font-size", "20"], 28, 100),
        (["--min-font-size", "60", "--max-font-size", "40"], 28, 100),
    ],
)
def test_cli_rejects_invalid_effective_font_size_ranges(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    configured_minimum: int,
    configured_maximum: int,
) -> None:
    config_path, _ = _workspace(tmp_path, with_entry=False)
    config_path.write_text(
        _CONFIG.replace(
            "  min_font_size: 28\n  max_font_size: 100",
            f"  min_font_size: {configured_minimum}\n  max_font_size: {configured_maximum}",
        ),
        encoding="utf-8",
    )

    assert (
        viewer.main(
            [
                "--config",
                str(config_path),
                "--entry",
                "@preview:1",
                *arguments,
                "--output",
                str(tmp_path / "preview.png"),
            ]
        )
        == 1
    )
    assert "invalid effective font-size range" in capsys.readouterr().err
    assert not (tmp_path / "preview.png").exists()


@pytest.mark.parametrize(
    ("resolution", "expected_bounds"),
    [
        (None, (48, 120)),
        ((1920, 1200), (24, 60)),
        ((1600, 900), (19, 49)),
    ],
)
def test_font_size_overrides_scale_from_design_canvas_not_requested_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolution: tuple[int, int] | None,
    expected_bounds: tuple[int, int],
) -> None:
    config_path, _ = _workspace(tmp_path, with_entry=False)
    configuration = load_application_config(config_path)
    specification = viewer._output_specification("16:10", resolution)

    bounds = _capture_rendered_bounds(
        monkeypatch,
        configuration,
        ("@preview", 1),
        specification,
        PresentationOverrides(min_font_size=48, max_font_size=120),
    )

    assert bounds == expected_bounds
    if resolution is not None:
        assert specification.requested_output_size == resolution
    if resolution == (1600, 900):
        assert specification.presentation_canvas_size != resolution


@pytest.mark.parametrize("quotation_number", [1, 3])
def test_viewer_automatic_fitting_obeys_shared_effective_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    quotation_number: int,
) -> None:
    config_path, _ = _workspace(tmp_path, with_entry=False)
    configuration = load_application_config(config_path)
    specification = viewer._output_specification("16:10", (1920, 1200))
    rendered_sizes: list[int] = []
    layout = preparation.layout_composition

    def capture(*args, **kwargs):
        fitted = layout(*args, **kwargs)
        rendered_sizes.append(fitted.quotation.font_size)
        return fitted

    monkeypatch.setattr(preparation, "layout_composition", capture)
    image = viewer.render_preview(configuration, ("@preview", quotation_number), specification)
    image.close()
    assert (
        viewer.main(
            [
                "--config",
                str(config_path),
                "--entry",
                f"@preview:{quotation_number}",
                "--min-font-size",
                "40",
                "--max-font-size",
                "40",
                "--resolution",
                "1920",
                "1200",
                "--output",
                str(tmp_path / "constrained.png"),
            ]
        )
        == 0
    )

    assert rendered_sizes[0] > 20
    assert rendered_sizes[1] == 20


def test_debug_layout_cli_uses_shared_literary_qr_and_nine_slice_overlays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, _ = _workspace(tmp_path, with_entry=False)
    diagnostics = SimpleNamespace(
        geometry=SimpleNamespace(
            presentation_literary_bounds=(10, 10, 150, 90),
            design_canvas_size=(160, 100),
        ),
        qr_placement=SimpleNamespace(presentation_allocation_bounds=(100, 60, 120, 80)),
        nine_slice_guides=(SimpleNamespace(layer_index=1, x_bounds=(0, 30, 130, 160), y_bounds=(0, 40, 60, 100)),),
    )

    def prepare(_snapshot, _stages, _configuration, specifications, **kwargs):
        image = Image.new("RGB", (160, 100), "white")
        kwargs["on_presentation_image"](specifications[0], image, diagnostics)
        return {specifications[0]: (image,)}

    monkeypatch.setattr(viewer, "prepare_daily_images", prepare)

    output = tmp_path / "debug.png"
    assert (
        viewer.main(
            [
                "--config",
                str(config_path),
                "--entry",
                "@preview:2",
                "--resolution",
                "160",
                "100",
                "--output",
                str(output),
                "--debug-layout",
            ]
        )
        == 0
    )
    with Image.open(output) as image:
        assert image.getpixel((10, 50)) == (127, 127, 127)
        assert image.getpixel((100, 65)) == (255, 0, 255)
        assert image.getpixel((30, 50)) == (255, 25, 25)


def test_runtime_and_viewer_share_presentation_construction_and_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, _ = _workspace(tmp_path, with_entry=False)
    configuration = load_application_config(config_path)
    entry, quotation = viewer._select_entry(configuration, ("@preview", 2))
    runtime_snapshot = application._build_snapshot(configuration, entry, quotation, date.today())
    viewer_snapshot = build_presentation_snapshot(configuration, entry, quotation, date.today())
    resolutions = []
    layout_bounds: list[tuple[int, int]] = []
    resolve_choices = preparation._resolve_presentation_choices
    layout = preparation.layout_composition

    def capture_resolution(*args, **kwargs):
        resolutions.append(kwargs["overrides"])
        return resolve_choices(*args, **kwargs)

    def capture_layout(*args, **kwargs):
        layout_bounds.append((args[4], args[5]))
        return layout(*args, **kwargs)

    monkeypatch.setattr(preparation, "_resolve_presentation_choices", capture_resolution)
    monkeypatch.setattr(preparation, "layout_composition", capture_layout)
    specification = viewer._output_specification("16:10", (320, 200))
    runtime_images = prepare_daily_images(
        runtime_snapshot,
        resolve_reveal_stages(runtime_snapshot)[-1:],
        configuration,
        (specification,),
    )
    try:
        viewer_image = viewer.render_preview(
            configuration,
            ("@preview", 2),
            specification,
            overrides=PresentationOverrides(style="left-aligned", min_font_size=48, max_font_size=120),
        )
        viewer_image.close()
    finally:
        for images in runtime_images.values():
            for image in images:
                image.close()

    assert runtime_snapshot == viewer_snapshot
    assert len(resolutions) == 2
    assert resolutions[0] == PresentationOverrides()
    assert resolutions[1] == PresentationOverrides(style="left-aligned", min_font_size=48, max_font_size=120)
    assert layout_bounds == [(2, 8), (4, 10)]


def test_presentation_snapshots_capture_shared_entry_actions(tmp_path: Path) -> None:
    config_path, content_directory = _workspace(tmp_path, with_entry=False)
    configuration = load_application_config(config_path)
    content_file = content_directory / "actions.yaml"
    content_file.write_text(
        """\
id: action-entry
actions:
  - type: opaque-action
    visibility: [internal]
    payload: |
      first line
        indented line
quotations:
  - First quotation.
  - Second quotation.
""",
        encoding="utf-8",
    )
    entry = load_content_library(content_directory)[0]

    snapshots = tuple(
        build_presentation_snapshot(configuration, entry, quotation, date(2026, 11, 15))
        for quotation in entry.quotations
    )

    assert len(snapshots) == 2
    assert all(snapshot.actions == entry.actions for snapshot in snapshots)
    assert all(snapshot.actions[0].payload == "first line\n  indented line\n" for snapshot in snapshots)


def _push_destination(
    identifier: str,
    specification: ResolvedOutputSpecification,
    *,
    participating: bool = True,
    withdrawn: bool = False,
    available: bool = True,
    supports_transient: bool = True,
) -> dict[str, object]:
    return {
        "identifier": identifier,
        "audience": "internal",
        "output_specification": specification,
        "supports_transient": supports_transient,
        "participating": participating,
        "withdrawn": withdrawn,
        "available": available,
    }


def _assert_image_closed(image: Image.Image) -> None:
    with pytest.raises(ValueError, match="closed"):
        image.getpixel((0, 0))


@pytest.mark.parametrize(
    "arguments",
    [
        ["--image", "candidate.png"],
        ["--image", "candidate.png", "--push", "window"],
        ["--image", "candidate.png", "--push", "@all"],
    ],
)
def test_finished_image_arguments_parse(arguments: list[str]) -> None:
    parsed = viewer._parser().parse_args(arguments)

    assert parsed.image == Path("candidate.png")
    assert parsed.push == (arguments[-1] if "--push" in arguments else None)


@pytest.mark.parametrize(
    ("extra_arguments", "diagnostic"),
    [
        (["--config", "config.yaml"], "--config"),
        (["--entry", "entry"], "--entry"),
        (["--font", "font"], "--font"),
        (["--quotation-face", "face"], "--quotation-face"),
        (["--source-face", "face"], "--source-face"),
        (["--attribution-face", "face"], "--attribution-face"),
        (["--min-font-size", "12"], "--min-font-size"),
        (["--max-font-size", "20"], "--max-font-size"),
        (["--background", "paper"], "--background"),
        (["--decoration", "border"], "--decoration"),
        (["--text-color", "black"], "--text-color"),
        (["--tint", "blue"], "--tint"),
        (["--style", "centered"], "--style"),
        (["--qr-external", "payload"], "--qr-external"),
        (["--qr-internal", "payload"], "--qr-internal"),
        (["--no-qr"], "--no-qr"),
        (["--aspect", "16:9"], "--aspect"),
        (["--resolution", "320", "200"], "--resolution"),
        (["--output", "copy.png"], "--output"),
        (["--debug-layout"], "--debug-layout"),
        (["--list-destinations"], "--image"),
    ],
)
def test_finished_image_rejects_presentation_and_geometry_controls(
    extra_arguments: list[str], diagnostic: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(viewer, "run_image_viewer", lambda *_: pytest.fail("image viewer was started"))

    with pytest.raises(SystemExit) as error:
        viewer.main(["--image", "candidate.png", *extra_arguments])

    assert error.value.code == 2
    assert diagnostic in capsys.readouterr().err


def test_finished_image_push_rejects_presentation_controls(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(viewer, "_run_push", lambda *_args, **_kwargs: pytest.fail("push was dispatched"))

    with pytest.raises(SystemExit) as error:
        viewer.main(["--image", "candidate.png", "--push", "window", "--style", "centered"])

    assert error.value.code == 2
    assert "--style" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("arguments", "diagnostic"),
    [
        (["--push", "window", "--window"], "--window"),
        (["--push", "window", "--output", "preview.png"], "--output"),
        (["--push", "window", "--aspect", "16:9"], "--aspect"),
        (["--push", "window", "--resolution", "320", "200"], "--resolution"),
        (["--push", "window", "--list-destinations"], "--list-destinations"),
    ],
)
def test_push_rejects_local_output_and_discovery_conflicts(
    arguments: list[str], diagnostic: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(viewer, "_run_push", lambda *_args, **_kwargs: pytest.fail("push was dispatched"))

    with pytest.raises(SystemExit) as error:
        viewer.main(arguments)

    assert error.value.code == 2
    assert diagnostic in capsys.readouterr().err


def test_push_arguments_keep_presentation_selection_and_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(viewer, "_run_push", lambda target, **kwargs: captured.update(target=target, **kwargs) or 0)

    assert (
        viewer.main(
            [
                "--config",
                "custom.yaml",
                "--entry",
                "johnson-maggie:6",
                "--font",
                "test-font",
                "--decoration",
                "test-frame",
                "--no-qr",
                "--push",
                "wquxga",
            ]
        )
        == 0
    )
    assert captured["target"] == "wquxga"
    assert captured["config_file"] == "custom.yaml"
    assert captured["selector"] == ("johnson-maggie", 6)
    overrides = captured["overrides"]
    assert isinstance(overrides, PresentationOverrides)
    assert overrides.font == "test-font"
    assert overrides.decoration == "test-frame"
    assert overrides.qr_enabled is False


@pytest.mark.parametrize(
    ("target", "destinations", "diagnostic"),
    [
        ("missing", (_push_destination("window", ResolvedOutputSpecification("16:9", (320, 180))),), "unknown"),
        (
            "withdrawn",
            (
                _push_destination(
                    "withdrawn",
                    ResolvedOutputSpecification("16:9", (320, 180)),
                    participating=False,
                    withdrawn=True,
                ),
            ),
            "intentionally withdrawn",
        ),
        (
            "unsupported",
            (
                _push_destination(
                    "unsupported",
                    ResolvedOutputSpecification("16:9", (320, 180)),
                    supports_transient=False,
                ),
            ),
            "unsupported",
        ),
        (
            "@all",
            (
                _push_destination(
                    "unsupported",
                    ResolvedOutputSpecification("16:9", (320, 180)),
                    supports_transient=False,
                ),
            ),
            "unsupported",
        ),
        ("@all", (), "no resident destinations remain participating"),
        (
            "@all",
            (
                _push_destination(
                    "withdrawn",
                    ResolvedOutputSpecification("16:9", (320, 180)),
                    participating=False,
                    withdrawn=True,
                ),
            ),
            "no resident destinations remain participating",
        ),
    ],
)
def test_push_rejects_invalid_discovered_destinations_before_loading_or_rendering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
    destinations: tuple[dict[str, object], ...],
    diagnostic: str,
) -> None:
    paths = SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")

    class Client:
        def __init__(self, _metadata_path: Path) -> None:
            pass

        def discover(self):
            return destinations

    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: paths)
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(viewer, "load_application_config", lambda *_: pytest.fail("configuration loaded"))
    monkeypatch.setattr(viewer, "_render_push_variants", lambda *_args, **_kwargs: pytest.fail("rendered"))

    assert viewer.main(["--push", target]) == 1
    assert diagnostic in capsys.readouterr().err


@pytest.mark.parametrize("arguments", [[], ["--image", "input.png"], ["--list-destinations"]])
def test_all_day_requires_push(arguments):
    with pytest.raises(SystemExit) as error:
        viewer.main([*arguments, "--all-day"])
    assert error.value.code == 2


@pytest.mark.parametrize("arguments", [[], ["--image", "input.png"]])
def test_all_day_is_forwarded_for_generated_and_finished_pushes(monkeypatch, arguments):
    calls = []
    monkeypatch.setattr(viewer, "_run_push", lambda *args, **kwargs: calls.append((args, kwargs)) or 0)
    assert viewer.main([*arguments, "--push", "screen", "--all-day"]) == 0
    assert calls[0][0] == ("screen",)
    assert calls[0][1]["all_day"] is True
    assert calls[0][1].get("image_path") == (Path("input.png") if arguments else None)


@pytest.mark.parametrize("all_day", [False, True])
def test_image_push_discovers_before_loading_and_publishes_exact_pixels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], all_day: bool
) -> None:
    image_path = tmp_path / "finished.png"
    source = Image.new("RGB", (320, 240), (10, 20, 30))
    source.save(image_path)
    source.close()
    paths = SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")
    specification = ResolvedOutputSpecification("4:3", (320, 240))
    destination = _push_destination("screen", specification, available=False)
    calls = []
    loaded_images = []
    load_finished_image = viewer._load_finished_image

    def load_image(path):
        image = load_finished_image(path)
        loaded_images.append(image)
        calls.append("load-image")
        return image

    class Client:
        def __init__(self, _metadata_path: Path) -> None:
            pass

        def discover(self):
            calls.append("discover")
            return (destination,)

        def publish_transient(self, target, specifications, images, *, audiences, on_accepted, all_day=False):
            calls.append("publish")
            assert all_day is expected_all_day
            assert target == "screen"
            assert specifications == {"screen": specification}
            assert audiences == {"screen": "internal"}
            assert set(images) == {"screen"}
            image = images["screen"]
            assert image.mode == "RGB"
            assert image.size == (320, 240)
            assert image.getpixel((0, 0)) == (10, 20, 30)
            on_accepted()
            return PublicationResult(PublicationStatus.SUCCEEDED, {"screen": (True, None)})

    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: paths)
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(viewer, "_load_finished_image", load_image)
    monkeypatch.setattr(viewer, "load_application_config", lambda *_: pytest.fail("configuration loaded"))
    monkeypatch.setattr(viewer, "_render_push_variants", lambda *_args, **_kwargs: pytest.fail("renderer invoked"))

    expected_all_day = all_day
    assert viewer.main(["--image", str(image_path), "--push", "screen", *(["--all-day"] if all_day else [])]) == 0
    assert calls == ["discover", "load-image", "publish"]
    output = capsys.readouterr().out
    assert "Push accepted; publication has begun." in output
    assert "Push completed successfully." in output
    _assert_image_closed(loaded_images[0])


def test_image_push_rejects_mismatched_dimensions_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    image_path = tmp_path / "finished.png"
    Image.new("RGB", (640, 480)).save(image_path)
    specification = ResolvedOutputSpecification("16:9", (320, 180))
    paths = SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")
    loaded_images = []

    class Client:
        def __init__(self, _metadata_path: Path) -> None:
            pass

        def discover(self):
            return (_push_destination("display", specification),)

        def publish_transient(self, *_args, **_kwargs):
            pytest.fail("mismatched image was submitted")

    load_image = viewer._load_finished_image

    def track_image(path):
        image = load_image(path)
        loaded_images.append(image)
        return image

    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: paths)
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(viewer, "_load_finished_image", track_image)
    monkeypatch.setattr(viewer, "load_application_config", lambda *_: pytest.fail("configuration loaded"))

    assert viewer.main(["--image", str(image_path), "--push", "display"]) == 1
    diagnostic = capsys.readouterr().err
    assert "image is 640x480" in diagnostic
    assert "destination 'display' requires 320x180" in diagnostic
    _assert_image_closed(loaded_images[0])


def test_image_push_all_preserves_destination_specs_and_reuses_same_raster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    image_path = tmp_path / "finished.png"
    Image.new("RGB", (320, 240), (10, 20, 30)).save(image_path)
    paths = SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")
    specifications = {
        "available": ResolvedOutputSpecification("4:3", (320, 240)),
        "unavailable": ResolvedOutputSpecification("16:10", (320, 240)),
    }
    destinations = (
        _push_destination("available", specifications["available"]),
        _push_destination("unavailable", specifications["unavailable"], available=False),
        _push_destination(
            "withdrawn",
            ResolvedOutputSpecification("16:9", (320, 180)),
            participating=False,
            withdrawn=True,
        ),
    )
    loaded_images = []

    class Client:
        def __init__(self, _metadata_path: Path) -> None:
            pass

        def discover(self):
            return destinations

        def publish_transient(self, target, destination_specs, images, *, audiences, on_accepted):
            assert target == "@all"
            assert destination_specs == specifications
            assert audiences == {"available": "internal", "unavailable": "internal"}
            assert set(images) == set(specifications)
            assert images["available"] is images["unavailable"]
            assert all(image.size == (320, 240) for image in images.values())
            assert all(image.getpixel((0, 0)) == (10, 20, 30) for image in images.values())
            on_accepted()
            return PublicationResult(
                PublicationStatus.SUCCEEDED,
                {identifier: (True, None) for identifier in destination_specs},
            )

    load_image = viewer._load_finished_image

    def track_image(path):
        image = load_image(path)
        loaded_images.append(image)
        return image

    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: paths)
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(viewer, "_load_finished_image", track_image)
    monkeypatch.setattr(viewer, "load_application_config", lambda *_: pytest.fail("configuration loaded"))
    monkeypatch.setattr(viewer, "_render_push_variants", lambda *_args, **_kwargs: pytest.fail("renderer invoked"))

    assert viewer.main(["--image", str(image_path), "--push", "@all"]) == 0
    assert "Push accepted; publication has begun." in capsys.readouterr().out
    _assert_image_closed(loaded_images[0])


def test_image_push_all_mismatch_rejects_every_destination_before_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    image_path = tmp_path / "finished.png"
    source = Image.new("RGB", (320, 240))
    source.save(image_path)
    source.close()
    paths = SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")
    destinations = (
        _push_destination("matching", ResolvedOutputSpecification("4:3", (320, 240))),
        _push_destination("different", ResolvedOutputSpecification("16:9", (320, 180))),
    )
    loaded_images = []
    load_finished_image = viewer._load_finished_image

    def track_image(path):
        image = load_finished_image(path)
        loaded_images.append(image)
        return image

    class Client:
        def __init__(self, _metadata_path: Path) -> None:
            pass

        def discover(self):
            return destinations

        def publish_transient(self, *_args, **_kwargs):
            pytest.fail("partially matching image was submitted")

    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: paths)
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(viewer, "_load_finished_image", track_image)

    assert viewer.main(["--image", str(image_path), "--push", "@all"]) == 1
    diagnostic = capsys.readouterr().err
    assert "destination 'different' requires 320x180" in diagnostic
    _assert_image_closed(loaded_images[0])


def test_image_push_rejects_unknown_destination_before_loading_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")
    destination = _push_destination("screen", ResolvedOutputSpecification("4:3", (320, 240)))

    class Client:
        def __init__(self, _metadata_path: Path) -> None:
            pass

        def discover(self):
            return (destination,)

    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: paths)
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(viewer, "_load_finished_image", lambda *_: pytest.fail("image was loaded"))

    assert viewer.main(["--image", "missing.png", "--push", "unknown"]) == 1
    assert "destination 'unknown' is unknown" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("target", "destination", "diagnostic"),
    [
        (
            "withdrawn",
            _push_destination(
                "withdrawn",
                ResolvedOutputSpecification("4:3", (320, 240)),
                participating=False,
                withdrawn=True,
            ),
            "intentionally withdrawn",
        ),
        (
            "unsupported",
            _push_destination(
                "unsupported",
                ResolvedOutputSpecification("4:3", (320, 240)),
                supports_transient=False,
            ),
            "unsupported",
        ),
        (
            "@all",
            _push_destination(
                "unsupported",
                ResolvedOutputSpecification("4:3", (320, 240)),
                supports_transient=False,
            ),
            "unsupported",
        ),
    ],
)
def test_image_push_rejects_ineligible_destination_before_loading_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
    destination: dict[str, object],
    diagnostic: str,
) -> None:
    paths = SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")

    class Client:
        def __init__(self, _metadata_path: Path) -> None:
            pass

        def discover(self):
            return (destination,)

    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: paths)
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(viewer, "_load_finished_image", lambda *_: pytest.fail("image was loaded"))

    assert viewer.main(["--image", "missing.png", "--push", target]) == 1
    assert diagnostic in capsys.readouterr().err


@pytest.mark.parametrize(
    ("outcome", "diagnostic"),
    [
        (PublicationResult(PublicationStatus.BUSY, {}), "busy"),
        (
            PublicationResult(PublicationStatus.FAILED, {"screen": (False, "device timed out")}),
            "push publication failed",
        ),
        (RuntimeUnconfirmed("publication outcome is unconfirmed"), "publication may have occurred"),
        (RuntimeAuthenticationError("runtime-control authentication failed"), "restart the resident Refrain runtime"),
        (RuntimeProtocolError("invalid publication response"), "runtime-control request failed"),
        (RuntimeUnavailable("resident runtime connection lost"), "resident runtime connection lost"),
    ],
)
def test_image_push_closes_image_after_terminal_runtime_outcomes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: PublicationResult | Exception,
    diagnostic: str,
) -> None:
    image_path = tmp_path / "finished.png"
    Image.new("RGB", (320, 240)).save(image_path)
    paths = SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")
    specification = ResolvedOutputSpecification("4:3", (320, 240))
    loaded_images = []
    load_finished_image = viewer._load_finished_image

    def track_image(path):
        image = load_finished_image(path)
        loaded_images.append(image)
        return image

    class Client:
        def __init__(self, _metadata_path: Path) -> None:
            pass

        def discover(self):
            return (_push_destination("screen", specification),)

        def publish_transient(self, _target, _specifications, _images, *, audiences, on_accepted):
            if isinstance(outcome, RuntimeUnconfirmed):
                on_accepted()
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: paths)
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(viewer, "_load_finished_image", track_image)

    assert viewer.main(["--image", str(image_path), "--push", "screen"]) == 1
    assert diagnostic in capsys.readouterr().err
    _assert_image_closed(loaded_images[0])


@pytest.mark.parametrize("all_day", [False, True])
def test_push_all_uses_discovery_geometry_deduplicates_images_and_reports_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    all_day: bool,
) -> None:
    config_path, _ = _workspace(tmp_path, with_entry=False)
    configuration = load_application_config(config_path)
    paths = SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")
    specs = (
        ResolvedOutputSpecification("4:3", (320, 240)),
        ResolvedOutputSpecification("5:3", (320, 192)),
        ResolvedOutputSpecification("16:9", (320, 180)),
    )
    destinations = (
        _push_destination("window", specs[0]),
        _push_destination("failed:display", specs[1], available=False),
        _push_destination("first", specs[2]),
        _push_destination("second", specs[0]),
        _push_destination(
            "withdrawn",
            ResolvedOutputSpecification("16:9", (640, 360)),
            participating=False,
            withdrawn=True,
            supports_transient=False,
        ),
    )
    calls: list[str] = []
    rendered: dict[str, Image.Image] = {}
    captured: dict[str, object] = {}

    class Client:
        def __init__(self, _metadata_path: Path) -> None:
            pass

        def discover(self):
            calls.append("discover")
            return destinations

        def publish_transient(self, target, specifications, images, *, audiences, on_accepted, all_day=False):
            calls.append("publish")
            assert all_day is expected_all_day
            captured.update(target=target, specifications=specifications, images=images)
            assert target == "@all"
            assert specifications == {
                "window": specs[0],
                "failed:display": specs[1],
                "first": specs[2],
                "second": specs[0],
            }
            assert audiences == {identifier: "internal" for identifier in specifications}
            assert set(images) == set(specifications)
            assert images["window"] is images["second"]
            assert all(
                image.mode == "RGB" and image.size == specifications[identifier].requested_output_size
                for identifier, image in images.items()
            )
            on_accepted()
            captured["accepted_output"] = capsys.readouterr().out
            return PublicationResult(
                PublicationStatus.SUCCEEDED,
                {identifier: (True, None) for identifier in specifications},
            )

    def load_configuration(path, **kwargs):
        calls.append("load")
        return configuration

    def render(_configuration, selector, selected_destinations, **kwargs):
        calls.append("render")
        assert selector == ("@preview", 2)
        assert {destination["output_specification"] for destination in selected_destinations} == set(specs)
        assert kwargs["overrides"].qr_enabled is False
        variants = {spec: Image.new("RGB", spec.requested_output_size, "white") for spec in specs}
        rendered.update(
            {
                destination["identifier"]: variants[destination["output_specification"]]
                for destination in selected_destinations
            }
        )
        return rendered

    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: paths)
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(viewer, "load_application_config", load_configuration)
    monkeypatch.setattr(viewer, "_render_push_variants", render)

    expected_all_day = all_day
    assert (
        viewer.main(["--config", str(config_path), "--no-qr", "--push", "@all", *(["--all-day"] if all_day else [])])
        == 0
    )
    assert calls == ["discover", "load", "render", "publish"]
    output = capsys.readouterr().out
    assert "Push accepted; publication has begun." in captured["accepted_output"]
    assert "Push completed successfully." in output
    for image in rendered.values():
        _assert_image_closed(image)
    assert captured["images"] == rendered


@pytest.mark.parametrize("target,include_narrow", [("wide", True), ("@all", False), ("@all", True)])
@pytest.mark.parametrize("selection", ["global", "direct", "pool", "preference"])
def test_generated_push_inset_scope_uses_selected_discovered_aspects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, include_narrow: bool, selection: str
) -> None:
    config = _aspect_sensitive_configuration(tmp_path, global_insets=selection == "global")
    if selection == "preference":
        (tmp_path / "content" / "entry.yaml").write_text(_ENTRY + "decoration: wide-only\n", encoding="utf-8")
    destinations = (
        _push_destination("wide", ResolvedOutputSpecification("16:10", (320, 200))),
        _push_destination("other", ResolvedOutputSpecification("5:3", (320, 192))),
        _push_destination(
            "narrow",
            ResolvedOutputSpecification("4:3", (320, 240)),
            participating=include_narrow,
            withdrawn=not include_narrow,
        ),
    )
    published = []
    canonical_decorations = []
    resolve = viewer.resolve_canonical_presentation

    def resolve_presentation(*args, **kwargs):
        canonical = resolve(*args, **kwargs)
        canonical_decorations.append(canonical["decoration"])
        return canonical

    class Client:
        def __init__(self, _path):
            pass

        def discover(self):
            return destinations

        def publish_transient(self, runtime_target, specifications, images, *, audiences, on_accepted):
            published.append(set(images))
            assert runtime_target == target
            assert set(images) == set(specifications) == set(audiences)
            for identifier, image in images.items():
                assert image.size == specifications[identifier].requested_output_size
            on_accepted()
            return PublicationResult(PublicationStatus.SUCCEEDED, {identifier: (True, None) for identifier in images})

    monkeypatch.setattr(
        viewer, "resolve_application_paths", lambda: SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")
    )
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(viewer, "resolve_canonical_presentation", resolve_presentation)
    arguments = ["--config", str(config), "--entry", "requested-entry", "--push", target]
    if selection in {"direct", "pool"}:
        arguments += ["--decoration", "wide-only" if selection == "direct" else "@nested"]
    rejected = target == "@all" and include_narrow and selection != "preference"
    assert viewer.main(arguments) == (1 if rejected else 0)
    if rejected:
        assert not published
    else:
        assert published == [
            {"wide"} if target == "wide" else {d["identifier"] for d in destinations if d["participating"]}
        ]
        if selection == "preference":
            assert canonical_decorations == ["none" if include_narrow and target == "@all" else "wide-only"]


def test_explicit_push_preserves_destination_and_failed_participation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path, _ = _workspace(tmp_path, with_entry=False)
    configuration = load_application_config(config_path)
    spec = ResolvedOutputSpecification("16:9", (320, 180))
    paths = SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")
    destination = _push_destination("opaque:id", spec, available=False)
    image = Image.new("RGB", spec.requested_output_size)
    captured = {}

    class Client:
        def __init__(self, _metadata_path: Path) -> None:
            pass

        def discover(self):
            return (destination,)

        def publish_transient(self, target, specifications, images, *, audiences, on_accepted):
            captured.update(target=target, specifications=specifications, images=images)
            assert audiences == {"opaque:id": "internal"}
            on_accepted()
            return PublicationResult(PublicationStatus.SUCCEEDED, {"opaque:id": (True, None)})

    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: paths)
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(viewer, "load_application_config", lambda *_, **kwargs: configuration)
    monkeypatch.setattr(viewer, "_render_push_variants", lambda *_args, **_kwargs: {"opaque:id": image})

    assert viewer.main(["--config", str(config_path), "--push", "opaque:id"]) == 0
    assert captured["target"] == "opaque:id"
    assert captured["specifications"] == {"opaque:id": spec}
    assert captured["images"] == {"opaque:id": image}
    _assert_image_closed(image)
    assert "Push completed successfully." in capsys.readouterr().out


@pytest.mark.parametrize(
    ("result", "diagnostics"),
    [
        (PublicationResult(PublicationStatus.BUSY, {}), ("busy",)),
        (
            PublicationResult(PublicationStatus.FAILED, {"screen": (False, "device timed out")}),
            ("publication failed", "screen", "device timed out"),
        ),
        (PublicationResult(PublicationStatus.SUCCEEDED, {}), ("no terminal outcome reported",)),
    ],
)
def test_push_reports_busy_and_per_destination_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    result: PublicationResult,
    diagnostics: tuple[str, ...],
) -> None:
    config_path, _ = _workspace(tmp_path, with_entry=False)
    configuration = load_application_config(config_path)
    spec = ResolvedOutputSpecification("16:9", (320, 180))
    paths = SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")
    rendered = Image.new("RGB", spec.requested_output_size)

    class Client:
        def __init__(self, _metadata_path: Path) -> None:
            pass

        def discover(self):
            return (_push_destination("screen", spec),)

        def publish_transient(self, *_args, **_kwargs):
            return result

    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: paths)
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(viewer, "load_application_config", lambda *_, **kwargs: configuration)
    monkeypatch.setattr(viewer, "_render_push_variants", lambda *_args, **_kwargs: {"screen": rendered})

    assert viewer.main(["--config", str(config_path), "--push", "screen"]) == 1
    error = capsys.readouterr().err
    assert all(diagnostic in error for diagnostic in diagnostics)
    _assert_image_closed(rendered)


@pytest.mark.parametrize(
    ("error", "diagnostic"),
    [
        (RuntimeUnavailable("No resident Refrain runtime is available"), "No resident Refrain"),
        (RuntimeAuthenticationError("runtime-control authentication failed"), "authentication failed"),
        (RuntimeUnsupportedProtocol("unsupported runtime-control protocol"), "versions are compatible"),
        (RuntimeProtocolError("invalid publication response"), "runtime-control protocol error"),
    ],
)
def test_push_control_errors_are_actionable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    diagnostic: str,
) -> None:
    paths = SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")

    class Client:
        def __init__(self, _metadata_path: Path) -> None:
            pass

        def discover(self):
            raise error

    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: paths)
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(viewer, "load_application_config", lambda *_: pytest.fail("configuration loaded"))

    assert viewer.main(["--push", "screen"]) == 1
    assert diagnostic in capsys.readouterr().err


@pytest.mark.parametrize(
    ("outcome", "expected_diagnostic"),
    [
        (RuntimeProtocolError("invalid publication response"), "runtime-control request failed"),
        (RuntimeUnconfirmed("publication outcome is unconfirmed"), "publication may have occurred"),
        (RuntimeUnavailable("resident runtime connection lost"), "resident runtime connection lost"),
    ],
)
def test_push_closes_images_when_submission_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: Exception,
    expected_diagnostic: str,
) -> None:
    config_path, _ = _workspace(tmp_path, with_entry=False)
    configuration = load_application_config(config_path)
    spec = ResolvedOutputSpecification("16:9", (320, 180))
    paths = SimpleNamespace(control_metadata_file=tmp_path / "endpoint.json")
    rendered = Image.new("RGB", spec.requested_output_size)

    class Client:
        def __init__(self, _metadata_path: Path) -> None:
            pass

        def discover(self):
            return (_push_destination("screen", spec),)

        def publish_transient(self, *_args, **_kwargs):
            raise outcome

    monkeypatch.setattr(viewer, "resolve_application_paths", lambda: paths)
    monkeypatch.setattr(viewer, "RuntimeControlClient", Client)
    monkeypatch.setattr(viewer, "load_application_config", lambda *_, **kwargs: configuration)
    monkeypatch.setattr(viewer, "_render_push_variants", lambda *_args, **_kwargs: {"screen": rendered})

    assert viewer.main(["--config", str(config_path), "--push", "screen"]) == 1
    assert expected_diagnostic in capsys.readouterr().err
    _assert_image_closed(rendered)


def test_render_preview_variants_use_discovered_specs_and_shared_choices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, _ = _workspace(tmp_path, with_entry=False)
    configuration = load_application_config(config_path)
    specifications = (
        ResolvedOutputSpecification("4:3", (320, 240)),
        ResolvedOutputSpecification("5:3", (320, 192)),
        ResolvedOutputSpecification("16:9", (320, 180)),
    )
    choices_seen = []
    prepare_one = preparation._prepare_daily_images_for_specification

    def capture_choices(*args, **kwargs):
        choices_seen.append(args[4])
        return prepare_one(*args, **kwargs)

    monkeypatch.setattr(preparation, "_prepare_daily_images_for_specification", capture_choices)
    images = viewer.render_preview_variants(
        configuration,
        ("@preview", 2),
        (*specifications, specifications[0]),
        overrides=PresentationOverrides(qr_enabled=False),
    )
    try:
        assert set(images) == set(specifications)
        assert len(choices_seen) == len(specifications)
        assert all(choice is choices_seen[0] for choice in choices_seen)
        for specification, image in images.items():
            assert image.mode == "RGB"
            assert image.size == specification.requested_output_size
    finally:
        for image in images.values():
            image.close()
