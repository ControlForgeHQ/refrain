from __future__ import annotations

from dataclasses import replace
from datetime import time
from pathlib import Path

import pytest
from PIL import Image, ImageChops

import refrain.application as application
import refrain.information_view as information_view
import refrain.preparation as preparation
from refrain.config import (
    ApplicationConfiguration,
    DecorationLayerResource,
    DecorationResource,
    DestinationPresentation,
    DisplayBackendConfiguration,
    DisplayOutputConfiguration,
    FontResource,
    PreparedImageVariantKey,
    RevealSchedule,
)
from refrain.geometry import PresentationInsets, ResolvedOutputSpecification
from refrain.renderer import CompositionVisibility


@pytest.fixture
def configuration(tmp_path: Path) -> ApplicationConfiguration:
    font = Path(__file__).parent / "fixtures" / "fonts" / "Lora-Regular.ttf"
    return ApplicationConfiguration(
        file=tmp_path / "config.yaml",
        display_backends=(),
        day_start=time(6),
        content_directory=tmp_path / "content",
        reveal=RevealSchedule(time(12), time(18)),
        presentation_insets=PresentationInsets(384, 384, 216, 216),
        fonts={"lora": FontResource("lora", font, bundled=False)},
        default_fonts=("lora",),
        min_font_size=40,
        max_font_size=120,
        palette={"black": "#000000", "red": "#cc0000"},
    )


def test_fallback_uses_shared_fully_visible_literary_pipeline_without_state(configuration, tmp_path, monkeypatch):
    compositions = []
    visibility = []
    original_layout = preparation.layout_composition
    original_render = preparation.render_reveal_stages

    def capture_layout(composition, *args, **kwargs):
        compositions.append(composition)
        return original_layout(composition, *args, **kwargs)

    def capture_render(background, font, layout, stages, **kwargs):
        visibility.extend(stages)
        return original_render(background, font, layout, stages, **kwargs)

    monkeypatch.setattr(preparation, "layout_composition", capture_layout)
    monkeypatch.setattr(preparation, "render_reveal_stages", capture_render)
    monkeypatch.setattr(
        information_view, "_read_logo", lambda *_: pytest.fail("fallback must not use information-view branding")
    )
    existing = tmp_path / "state.json"
    existing.write_bytes(b"existing state")
    specification = ResolvedOutputSpecification("16:10", (800, 500))
    images = information_view.prepare_no_eligible_fallback(configuration, (specification,))
    try:
        image = images[specification][0]
        assert image.mode == "RGB"
        assert image.size == (800, 500)
        assert len(images[specification]) == 1
        assert compositions[0].quotation == information_view._QUOTATION
        assert compositions[0].quotation == (
            "“The world is already full of remarkable things; we don't necessarily need to make them louder, "
            "bigger, or more complicated. Sometimes we just need to become better at noticing them.”"
        )
        assert compositions[0].attribution == "Forge, Refrain Development Team"
        assert compositions[0].source is None
        assert visibility == [CompositionVisibility(quotation=True, source=False, attribution=True)]
        assert existing.read_bytes() == b"existing state"
        assert sorted(path.name for path in tmp_path.iterdir()) == ["state.json"]
    finally:
        for stages in images.values():
            for image in stages:
                image.close()


def test_fallback_applies_destination_overrides_and_uses_one_canonical_choice(configuration, monkeypatch):
    specification = ResolvedOutputSpecification("16:10", (800, 500))
    red = PreparedImageVariantKey(specification, DestinationPresentation(text_color=("red",), font="lora"))
    calls = []
    original = preparation.resolve_canonical_presentation

    def capture_canonical(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(preparation, "resolve_canonical_presentation", capture_canonical)
    images = information_view.prepare_no_eligible_fallback(configuration, (specification, red))
    try:
        assert calls == [1]
        with ImageChops.difference(images[specification][0], images[red][0]) as difference:
            assert difference.getbbox() is not None
        assert images[red][0].size == specification.requested_output_size
    finally:
        for stages in images.values():
            for image in stages:
                image.close()


def test_fallback_resolves_audience_defaults_and_suppression(configuration):
    specification = ResolvedOutputSpecification("16:10", (800, 500))
    outputs = (
        DisplayOutputConfiguration("external", specification, audience="external"),
        DisplayOutputConfiguration(
            "internal",
            specification,
            DestinationPresentation(qr_enabled=False),
            audience="internal",
        ),
    )
    configuration = replace(
        configuration,
        display_backends=(DisplayBackendConfiguration("publish", outputs),),
        qr_defaults={"external": "external payload", "internal": "internal payload"},
    )

    destination_keys, declarations = application._fallback_destination_requirements(configuration)

    external_key = destination_keys["external"]
    internal_key = destination_keys["internal"]
    assert external_key != internal_key
    assert declarations[external_key] == {"payload": "external payload", "visibility": ["external"]}
    assert declarations[internal_key] is None


def test_fallback_absent_and_null_audience_defaults_share_qr_free_variant(configuration):
    specification = ResolvedOutputSpecification("16:10", (800, 500))
    outputs = (
        DisplayOutputConfiguration("external", specification, audience="external"),
        DisplayOutputConfiguration("internal", specification, audience="internal"),
    )
    configuration = replace(
        configuration,
        display_backends=(DisplayBackendConfiguration("publish", outputs),),
        qr_defaults={"external": None},
    )

    destination_keys, declarations = application._fallback_destination_requirements(configuration)

    assert destination_keys["external"] == destination_keys["internal"] == specification
    assert declarations == {specification: None}


def test_fallback_identical_audience_defaults_share_preparation_key(configuration):
    specification = ResolvedOutputSpecification("16:10", (800, 500))
    outputs = (
        DisplayOutputConfiguration("external", specification, audience="external"),
        DisplayOutputConfiguration("internal", specification, audience="internal"),
    )
    configuration = replace(
        configuration,
        display_backends=(DisplayBackendConfiguration("publish", outputs),),
        qr_defaults={"external": "shared payload", "internal": "shared payload"},
    )

    destination_keys, declarations = application._fallback_destination_requirements(configuration)

    assert destination_keys["external"] == destination_keys["internal"]
    assert declarations == {destination_keys["external"]: {"payload": "shared payload", "visibility": ["external"]}}


def test_fallback_renders_each_audience_qr_declaration(configuration, monkeypatch):
    specification = ResolvedOutputSpecification("16:10", (800, 500))
    external = PreparedImageVariantKey(specification, DestinationPresentation(), "external payload")
    internal = PreparedImageVariantKey(specification, DestinationPresentation(), "internal payload")
    declarations = {
        external: {"payload": "external payload", "visibility": ["external"]},
        internal: {"payload": "internal payload", "visibility": ["internal"]},
    }
    rendered_payloads = []
    render_qr = preparation.render_qr_code

    def capture_qr(parameters, canvas_size, placement):
        rendered_payloads.append(parameters.url)
        return render_qr(parameters, canvas_size, placement)

    monkeypatch.setattr(preparation, "render_qr_code", capture_qr)
    images = information_view.prepare_no_eligible_fallback(
        configuration,
        (external, internal),
        qr_declarations_by_variant=declarations,
    )
    try:
        assert rendered_payloads == ["external payload", "internal payload"]
        with ImageChops.difference(images[external][0], images[internal][0]) as difference:
            assert difference.getbbox() is not None
    finally:
        for stages in images.values():
            for image in stages:
                image.close()


@pytest.mark.parametrize("defaults", [{}, {"external": None}])
def test_fallback_actual_preparation_keeps_absent_and_null_audience_defaults_qr_free(
    configuration, monkeypatch, defaults
):
    specification = ResolvedOutputSpecification("16:10", (800, 500))
    output = DisplayOutputConfiguration("external", specification, audience="external")
    configuration = replace(
        configuration,
        display_backends=(DisplayBackendConfiguration("publish", (output,)),),
        qr_defaults=defaults,
    )
    destination_keys, declarations = application._fallback_destination_requirements(configuration)
    monkeypatch.setattr(
        preparation,
        "render_qr_code",
        lambda *_args, **_kwargs: pytest.fail("an absent or null audience default must not render QR"),
    )

    images = information_view.prepare_no_eligible_fallback(
        configuration,
        tuple(destination_keys.values()),
        qr_declarations_by_variant=declarations,
    )
    try:
        assert tuple(images) == (specification,)
        assert images[specification][0].size == specification.requested_output_size
    finally:
        for stages in images.values():
            for image in stages:
                image.close()


def test_fallback_actual_preparation_honors_destination_qr_suppression(configuration, monkeypatch):
    specification = ResolvedOutputSpecification("16:10", (800, 500))
    output = DisplayOutputConfiguration(
        "external",
        specification,
        DestinationPresentation(qr_enabled=False),
        audience="external",
    )
    configuration = replace(
        configuration,
        display_backends=(DisplayBackendConfiguration("publish", (output,)),),
        qr_defaults={"external": "configured payload"},
    )
    destination_keys, declarations = application._fallback_destination_requirements(configuration)
    monkeypatch.setattr(
        preparation,
        "render_qr_code",
        lambda *_args, **_kwargs: pytest.fail("destination QR suppression must prevent rasterization"),
    )

    images = information_view.prepare_no_eligible_fallback(
        configuration,
        tuple(destination_keys.values()),
        qr_declarations_by_variant=declarations,
    )
    try:
        assert destination_keys["external"].qr_payload is None
        assert declarations[destination_keys["external"]] is None
        assert len(images[destination_keys["external"]]) == 1
    finally:
        for stages in images.values():
            for image in stages:
                image.close()


def test_fallback_actual_preparation_suppresses_qr_for_insufficient_geometry(configuration, monkeypatch, caplog):
    specification = ResolvedOutputSpecification("16:10", (624, 390))
    configuration = replace(configuration, presentation_insets=PresentationInsets(0, 0, 0, 0))
    key = PreparedImageVariantKey(specification, DestinationPresentation(), "configured payload")
    monkeypatch.setattr(
        preparation,
        "render_qr_code",
        lambda *_args, **_kwargs: pytest.fail("an unviable QR allocation must not be rasterized"),
    )

    images = information_view.prepare_no_eligible_fallback(
        configuration,
        (key,),
        qr_declarations_by_variant={key: {"payload": "configured payload", "visibility": ["external"]}},
    )
    try:
        assert images[key][0].size == (624, 390)
        assert "complete 41-module QR footprint" in caplog.text
    finally:
        for stages in images.values():
            for image in stages:
                image.close()


def test_fallback_actual_preparation_respects_decoration_qr_readiness(configuration, tmp_path, monkeypatch):
    layer_path = tmp_path / "frame.png"
    with Image.new("RGBA", (8, 8), (0, 0, 0, 0)) as layer:
        layer.save(layer_path)
    decoration = DecorationResource(
        "frame",
        (DecorationLayerResource(layer_path, "contain", tintable=False),),
        False,
        tintable=False,
        qr_ready=False,
    )
    configuration = replace(
        configuration,
        decorations={"frame": decoration},
        default_decorations=("frame",),
    )
    specification = ResolvedOutputSpecification("16:10", (800, 500))
    key = PreparedImageVariantKey(specification, DestinationPresentation(), "configured payload")
    monkeypatch.setattr(
        preparation,
        "render_qr_code",
        lambda *_args, **_kwargs: pytest.fail("a decoration not marked qr_ready must suppress QR"),
    )

    images = information_view.prepare_no_eligible_fallback(
        configuration,
        (key,),
        qr_declarations_by_variant={key: {"payload": "configured payload", "visibility": ["external"]}},
    )
    try:
        assert len(images[key]) == 1
    finally:
        for stages in images.values():
            for image in stages:
                image.close()


def test_fallback_actual_preparation_selects_conditional_artwork_from_qr_availability(
    configuration, tmp_path, monkeypatch
):
    layer_paths = {condition: tmp_path / f"{condition}.png" for condition in ("always", "qr", "no-qr")}
    for path in layer_paths.values():
        with Image.new("RGBA", (4, 4), (255, 0, 0, 255)) as layer:
            layer.save(path)
    decoration = DecorationResource(
        "conditional",
        tuple(
            DecorationLayerResource(path, "contain", condition=condition, tintable=False)
            for condition, path in layer_paths.items()
        ),
        False,
        tintable=False,
    )
    configuration = replace(
        configuration,
        decorations={"conditional": decoration},
        default_decorations=("conditional",),
    )
    specification = ResolvedOutputSpecification("16:10", (800, 500))
    qr_key = PreparedImageVariantKey(specification, DestinationPresentation(), "configured payload")
    no_qr_key = PreparedImageVariantKey(specification, DestinationPresentation(qr_enabled=False))
    declarations = {
        qr_key: {"payload": "configured payload", "visibility": ["external"]},
        no_qr_key: None,
    }
    active_conditions = {}
    eligible_layers = preparation._eligible_decoration_layers

    def capture_layers(selected, qr_available):
        layers = eligible_layers(selected, qr_available)
        key = qr_key if qr_available else no_qr_key
        active_conditions[key] = tuple(layer.condition for layer in layers)
        return layers

    monkeypatch.setattr(preparation, "_eligible_decoration_layers", capture_layers)
    images = information_view.prepare_no_eligible_fallback(
        configuration,
        (qr_key, no_qr_key),
        qr_declarations_by_variant=declarations,
    )
    try:
        assert active_conditions[qr_key] == ("always", "qr")
        assert active_conditions[no_qr_key] == ("always", "no-qr")
    finally:
        for stages in images.values():
            for image in stages:
                image.close()


def test_fallback_actual_preparation_reevaluates_qr_after_decoration_recovery(configuration, tmp_path, monkeypatch):
    broken_layer = tmp_path / "broken-no-qr.png"
    broken_layer.write_bytes(b"not an image")
    decoration = DecorationResource(
        "not-qr-ready",
        (DecorationLayerResource(broken_layer, "contain", condition="no-qr"),),
        False,
        tintable=False,
        qr_ready=False,
    )
    configuration = replace(
        configuration,
        decorations={"not-qr-ready": decoration},
        default_decorations=("not-qr-ready",),
    )
    specification = ResolvedOutputSpecification("16:10", (800, 500))
    key = PreparedImageVariantKey(specification, DestinationPresentation(), "configured payload")
    eligibility = []
    qr_payloads = []
    eligible_layers = preparation._eligible_decoration_layers
    resolve_placement = preparation.resolve_qr_placement
    render_qr = preparation.render_qr_code

    def capture_layers(selected, qr_available):
        eligibility.append((None if selected is None else selected.identifier, qr_available))
        return eligible_layers(selected, qr_available)

    def capture_placement(specification, positioning=None):
        eligibility.append(("placement", positioning))
        return resolve_placement(specification, positioning)

    def capture_qr(parameters, canvas_size, placement):
        qr_payloads.append(parameters.url)
        return render_qr(parameters, canvas_size, placement)

    monkeypatch.setattr(preparation, "_eligible_decoration_layers", capture_layers)
    monkeypatch.setattr(preparation, "resolve_qr_placement", capture_placement)
    monkeypatch.setattr(preparation, "render_qr_code", capture_qr)
    images = information_view.prepare_no_eligible_fallback(
        configuration,
        (key,),
        qr_declarations_by_variant={key: {"payload": "configured payload", "visibility": ["external"]}},
    )
    try:
        assert eligibility == [("not-qr-ready", False), ("placement", None)]
        assert qr_payloads == ["configured payload"]
    finally:
        for stages in images.values():
            for image in stages:
                image.close()


def test_fallback_rejects_empty_output_specifications(configuration):
    with pytest.raises(preparation.DailyImagePreparationError, match="output_specifications"):
        information_view.prepare_no_eligible_fallback(configuration, ())


def test_fallback_releases_prepared_images_after_later_output_failure(configuration, monkeypatch):
    images = []
    original = preparation._prepare_daily_images_for_specification

    def fail_second(*args, **kwargs):
        if images:
            raise preparation.DailyImagePreparationError("test failure")
        result = original(*args, **kwargs)
        images.extend(result)
        return result

    monkeypatch.setattr(preparation, "_prepare_daily_images_for_specification", fail_second)
    with pytest.raises(preparation.DailyImagePreparationError, match="test failure"):
        information_view.prepare_no_eligible_fallback(
            configuration,
            (ResolvedOutputSpecification("16:10", (800, 500)), ResolvedOutputSpecification("4:3", (800, 600))),
        )
    assert len(images) == 1
    with pytest.raises(ValueError, match="closed"):
        images[0].getpixel((0, 0))
