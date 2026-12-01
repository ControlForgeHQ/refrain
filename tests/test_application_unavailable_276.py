from __future__ import annotations

import io
import json
import shutil
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Event

import pytest
import yaml
from PIL import Image, ImageChops
from test_application import RuntimeClock, Workspace, at, ordinary, run_continuously
from test_persistence import _write_document

import refrain.application as application
import refrain.display.coordinator as coordinator_module
import refrain.display.publication as publication_backend
import refrain.preparation as preparation
from refrain.display import DisplayBackendInitializationError, DisplayBackendUpdateError
from refrain.publication_storage import PublicationStore


@pytest.fixture
def workspace(tmp_path: Path) -> Workspace:
    return Workspace(tmp_path)


def test_uninitialized_unavailable_is_fatal(workspace: Workspace) -> None:
    shutil.rmtree(workspace.content)
    with pytest.raises(application.ApplicationError, match="initial presentation"):
        workspace.run(at(10, 8))
    assert not workspace.state.exists()


def test_invalid_sources_do_not_prevent_valid_unicode_selection_and_persistence(workspace: Workspace, caplog) -> None:
    workspace.entry("valid", 'quotations: ["  Café — line\\nnext  "]\nsource: "  Livre  "\nattribution: "Écrivain"\n')
    for field in ("quotations", "source", "attribution"):
        value = '["bad \\uD800"]' if field == "quotations" else '"bad \\uD800"'
        other = "" if field == "quotations" else 'quotations: ["valid"]\n'
        workspace.entry(f"bad-{field}", f"{other}{field}: {value}\n")
    workspace.entry("deep", "deep: " + "[" * 2000 + "0" + "]" * 2000)

    state, _ = workspace.run(at(10, 8))
    recovered = workspace.load()

    assert state == recovered
    assert recovered.snapshot.entry_id == "valid"
    assert recovered.snapshot.quotation_text == "  Café — line\nnext  "
    assert recovered.snapshot.source == "  Livre  "
    assert recovered.snapshot.attribution == "Écrivain"
    assert recovered.snapshot.quotation_identity in recovered.repetition_history
    assert len(workspace.history_records()) == 1
    for name in ("bad-quotations", "bad-source", "bad-attribution", "deep"):
        assert f"{name}.yaml" in caplog.text


@pytest.mark.parametrize("failure", ["invalid-unicode", "deep-yaml", "redirected-root"])
def test_unusable_library_preserves_committed_state(workspace: Workspace, failure: str, symlink_or_skip) -> None:
    ordinary(workspace)
    workspace.run(at(10, 8))
    original_state = workspace.state.read_bytes()
    original_history = workspace.history.read_bytes()
    checkpoint = workspace.state.with_name("publication.json")
    original_checkpoint = checkpoint.read_bytes()

    if failure == "redirected-root":
        outside = workspace.root / "outside"
        workspace.content.rename(outside)
        symlink_or_skip(workspace.content, outside, directory=True)
    else:
        contents = (
            'id: invalid\nquotations: ["bad \\uD800"]\n'
            if failure == "invalid-unicode"
            else "deep: " + "[" * 2000 + "0" + "]" * 2000
        )
        (workspace.content / "ordinary.yaml").write_text(contents, encoding="utf-8")

    state, display = workspace.run(at(11, 8))

    assert state == workspace.load()
    assert workspace.state.read_bytes() == original_state
    assert workspace.history.read_bytes() == original_history
    assert checkpoint.read_bytes() == original_checkpoint
    assert not display.images


def test_invalid_selection_replaced_using_recovered_revision_and_history(workspace: Workspace) -> None:
    ordinary(workspace)
    original, _ = workspace.run(at(10, 8))
    document = json.loads(workspace.state.read_bytes())
    document["state"]["highest_reveal_stage"] = True
    _write_document(workspace.state, document)

    replacement, _ = workspace.run(at(10, 8))

    assert replacement.revision == original.revision + 1
    assert replacement.repetition_history == original.repetition_history
    assert len(workspace.history_records()) == 2


def test_invalid_selection_and_unavailable_library_preserve_state(workspace: Workspace) -> None:
    ordinary(workspace)
    workspace.run(at(10, 8))
    document = json.loads(workspace.state.read_bytes())
    document["state"]["highest_reveal_stage"] = True
    _write_document(workspace.state, document)
    original = workspace.state.read_bytes()
    shutil.rmtree(workspace.content)

    result, display = workspace.run(at(10, 8))

    assert result is None
    assert workspace.state.read_bytes() == original
    assert not display.images


def test_resident_library_retry_is_monotonic_and_not_bypassed_by_wakes(workspace: Workspace, monkeypatch) -> None:
    ordinary(workspace)
    workspace.run(at(10, 8))
    original = workspace.state.read_bytes()
    shutil.rmtree(workspace.content)
    clock = RuntimeClock(at(11, 8))
    attempts = []
    select = application._select_snapshot

    def select_recording(*args, **kwargs):
        attempts.append(clock.elapsed)
        return select(*args, **kwargs)

    monkeypatch.setattr(application, "_select_snapshot", select_recording)
    wakes = iter((100, 199, 1))

    def wait(deadline, shutdown, **kwargs):
        elapsed = next(wakes, None)
        if elapsed is None:
            shutdown.set()
        else:
            assert workspace.state.read_bytes() == original
            clock.elapsed += elapsed
            clock.now += timedelta(seconds=elapsed)
            if clock.elapsed == 300:
                workspace.content.mkdir()
                ordinary(workspace)
        return shutdown.is_set()

    run_continuously(workspace, clock, monkeypatch, scheduling_wait=wait)

    assert attempts == [0, 300]
    assert workspace.load().revision == 2


def test_startup_fallback_rechecks_date_after_rendering(workspace: Workspace, monkeypatch) -> None:
    workspace.entry("special", 'eligibility:\n  - month: 3\n    day: 11\nquotations:\n  - "Tomorrow"\n')
    now = [at(10, 8)]
    images = []

    def prepare(configuration, keys, **kwargs):
        result = {
            key: (Image.new("RGB", getattr(key, "output_specification", key).requested_output_size),) for key in keys
        }
        images.extend(variant[0] for variant in result.values())
        now[0] = at(11, 8)
        return result

    monkeypatch.setattr(application, "prepare_no_eligible_fallback", prepare)
    result, display = workspace.run(at(10, 8), wall_clock=lambda: now[0])

    assert result.snapshot.display_date.day == 11
    assert len(display.images) == 1
    with pytest.raises(ValueError, match="closed"):
        images[0].getpixel((0, 0))


def test_unavailable_retry_immediately_restarts_on_different_date(workspace: Workspace, monkeypatch) -> None:
    ordinary(workspace)
    workspace.run(at(10, 8))
    shutil.rmtree(workspace.content)
    clock = RuntimeClock(at(11, 8))
    attempts = []
    select = application._select_snapshot

    def select_recording(*args, **kwargs):
        attempts.append((clock.now, clock.elapsed))
        return select(*args, **kwargs)

    monkeypatch.setattr(application, "_select_snapshot", select_recording)

    def wait(deadline, shutdown, **kwargs):
        if not attempts or len(attempts) == 1:
            clock.now = at(12, 8)
            clock.elapsed = 1
            workspace.content.mkdir()
            ordinary(workspace)
        else:
            shutdown.set()
        return shutdown.is_set()

    run_continuously(workspace, clock, monkeypatch, scheduling_wait=wait)

    assert [elapsed for _, elapsed in attempts] == [0, 1]
    assert workspace.load().snapshot.display_date.day == 12


def test_fallback_does_not_repeat_selection_until_next_date(workspace: Workspace, monkeypatch) -> None:
    workspace.entry("special", 'eligibility:\n  - month: 3\n    day: 11\nquotations:\n  - "Tomorrow"\n')
    clock = RuntimeClock(at(10, 8))
    attempts = []
    select = application._select_snapshot

    def select_recording(*args, **kwargs):
        attempts.append(args[1])
        return select(*args, **kwargs)

    def prepare(configuration, keys, **kwargs):
        return {
            key: (Image.new("RGB", getattr(key, "output_specification", key).requested_output_size),) for key in keys
        }

    monkeypatch.setattr(application, "_select_snapshot", select_recording)
    monkeypatch.setattr(application, "prepare_no_eligible_fallback", prepare)
    wakes = iter((at(10, 9), at(11, 8)))

    def wait(deadline, shutdown, **kwargs):
        when = next(wakes, None)
        if when is None:
            shutdown.set()
        else:
            clock.move(when)
        return shutdown.is_set()

    presentations, _, _ = run_continuously(workspace, clock, monkeypatch, scheduling_wait=wait)

    assert [day.day for day in attempts] == [10, 11]
    assert presentations.count((-1, attempts[0].toordinal())) == 1
    assert workspace.load().snapshot.display_date.day == 11
    assert len(workspace.history_records()) == 1


def test_fallback_then_unavailable_library_remains_resident_and_recovers(workspace: Workspace, monkeypatch) -> None:
    workspace.entry("special", 'eligibility:\n  - month: 4\nquotations:\n  - "Later"\n')
    clock = RuntimeClock(at(10, 8))
    attempts = []
    select = application._select_snapshot

    def select_recording(*args, **kwargs):
        attempts.append((args[1], clock.elapsed))
        return select(*args, **kwargs)

    def fallback(configuration, keys, **kwargs):
        return {
            key: (Image.new("RGB", getattr(key, "output_specification", key).requested_output_size),) for key in keys
        }

    monkeypatch.setattr(application, "_select_snapshot", select_recording)
    monkeypatch.setattr(application, "prepare_no_eligible_fallback", fallback)
    wakes = 0

    def wait(deadline, shutdown, **kwargs):
        nonlocal wakes
        wakes += 1
        if wakes == 1:
            shutil.rmtree(workspace.content)
            clock.now = at(11, 8)
            clock.elapsed = 1
        elif wakes == 2:
            clock.now += timedelta(seconds=300)
            clock.elapsed += 300
            workspace.content.mkdir()
            ordinary(workspace)
        else:
            shutdown.set()
        return shutdown.is_set()

    presentations, _, _ = run_continuously(workspace, clock, monkeypatch, scheduling_wait=wait)

    assert [elapsed for _, elapsed in attempts] == [0, 1, 301]
    assert presentations == [(-1, at(10, 8).date().toordinal()), (1, 0)]
    assert workspace.load().snapshot.display_date.day == 11


def test_invalid_selection_healthy_fallback_preserves_file(workspace: Workspace, monkeypatch) -> None:
    ordinary(workspace)
    workspace.run(at(10, 8))
    document = json.loads(workspace.state.read_bytes())
    document["state"]["highest_reveal_stage"] = True
    _write_document(workspace.state, document)
    original = workspace.state.read_bytes()
    (workspace.content / "ordinary.yaml").unlink()
    workspace.entry("special", 'eligibility:\n  - month: 4\nquotations:\n  - "Later"\n')

    def prepare(configuration, keys, **kwargs):
        return {
            key: (Image.new("RGB", getattr(key, "output_specification", key).requested_output_size),) for key in keys
        }

    monkeypatch.setattr(application, "prepare_no_eligible_fallback", prepare)
    result, display = workspace.run(at(10, 8))

    assert result is None
    assert workspace.state.read_bytes() == original
    assert len(workspace.history_records()) == 1
    assert len(display.images) == 1


def test_fallback_still_presents_startup_information_view(workspace: Workspace, monkeypatch) -> None:
    workspace.entry("special", 'eligibility:\n  - month: 4\nquotations:\n  - "Later"\n')
    workspace.config.write_text(workspace.config.read_text().replace("duration: 0", "duration: 60"))
    clock = RuntimeClock(at(10, 8))

    def information(configuration, specifications):
        return {key: (Image.new("RGB", key.requested_output_size),) for key in specifications}

    def fallback(configuration, keys, **kwargs):
        return {
            key: (Image.new("RGB", getattr(key, "output_specification", key).requested_output_size),) for key in keys
        }

    monkeypatch.setattr(application, "prepare_information_view", information)
    monkeypatch.setattr(application, "prepare_no_eligible_fallback", fallback)
    waits = 0

    def wait(deadline, wake_event, **kwargs):
        nonlocal waits
        waits += 1
        if waits == 1:
            clock.elapsed += 61
            clock.now += timedelta(seconds=61)
        else:
            clock.set()
        return wake_event.is_set()

    presentations, _, _ = run_continuously(
        workspace, clock, monkeypatch, scheduling_wait=wait, await_publication_before_scheduling=True
    )

    assert presentations == [application._INFORMATION_VIEW_IDENTITY, (-1, at(10, 8).date().toordinal())]
    assert not workspace.state.exists()


def test_unavailable_library_still_presents_information_without_shortening_retry(workspace: Workspace, monkeypatch):
    ordinary(workspace)
    workspace.run(at(10, 8))
    shutil.rmtree(workspace.content)
    workspace.config.write_text(workspace.config.read_text().replace("duration: 0", "duration: 60"))
    clock = RuntimeClock(at(11, 8))
    attempts = []
    select = application._select_snapshot

    def select_recording(*args, **kwargs):
        attempts.append(clock.elapsed)
        return select(*args, **kwargs)

    def information(configuration, specifications):
        return {key: (Image.new("RGB", key.requested_output_size),) for key in specifications}

    monkeypatch.setattr(application, "_select_snapshot", select_recording)
    monkeypatch.setattr(application, "prepare_information_view", information)
    wakes = iter((61, 239))

    def wait(deadline, wake_event, **kwargs):
        elapsed = next(wakes, None)
        if elapsed is None:
            clock.set()
        else:
            clock.elapsed += elapsed
            clock.now += timedelta(seconds=elapsed)
            if clock.elapsed == 300:
                workspace.content.mkdir()
                ordinary(workspace)
        return wake_event.is_set()

    presentations, _, _ = run_continuously(
        workspace, clock, monkeypatch, scheduling_wait=wait, await_publication_before_scheduling=True
    )

    assert attempts == [0, 300]
    assert presentations == [application._INFORMATION_VIEW_IDENTITY, (2, 0)]


def test_resident_discards_fallback_when_date_changes_during_rendering(workspace: Workspace, monkeypatch) -> None:
    workspace.entry("special", 'eligibility:\n  - month: 3\n    day: 11\nquotations:\n  - "Tomorrow"\n')
    clock = RuntimeClock(at(10, 8))

    def fallback(configuration, keys, **kwargs):
        images = {
            key: (Image.new("RGB", getattr(key, "output_specification", key).requested_output_size),) for key in keys
        }
        clock.move(at(11, 8))
        return images

    monkeypatch.setattr(application, "prepare_no_eligible_fallback", fallback)
    presentations, _, _ = run_continuously(workspace, clock, monkeypatch)

    assert all(identity[0] != -1 for identity in presentations)
    assert workspace.load().snapshot.display_date.day == 11


def test_fallback_render_failure_retries_without_reselecting(workspace: Workspace, monkeypatch) -> None:
    workspace.entry("special", 'eligibility:\n  - month: 4\nquotations:\n  - "Later"\n')
    clock = RuntimeClock(at(10, 8), retries=(lambda: None,))
    attempts = 0
    selections = 0
    select = application._select_snapshot

    def select_recording(*args, **kwargs):
        nonlocal selections
        selections += 1
        return select(*args, **kwargs)

    def fallback(configuration, keys, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise application.DailyImagePreparationError("render unavailable")
        return {
            key: (Image.new("RGB", getattr(key, "output_specification", key).requested_output_size),) for key in keys
        }

    monkeypatch.setattr(application, "_select_snapshot", select_recording)
    monkeypatch.setattr(application, "prepare_no_eligible_fallback", fallback)
    presentations, _, _ = run_continuously(workspace, clock, monkeypatch)

    assert selections == 1 and attempts == 2
    assert presentations == [(-1, at(10, 8).date().toordinal())]
    assert not workspace.state.exists()


def test_fallback_isolates_failed_variant_and_retries_only_that_variant(workspace: Workspace, monkeypatch) -> None:
    workspace.entry("special", 'eligibility:\n  - month: 4\nquotations:\n  - "Later"\n')
    workspace.config.write_text(
        workspace.config.read_text().replace(
            '  - id: epaper\n    type: "waveshare-13in3-e"\n    audience: "internal"',
            '  - id: healthy\n    type: publish\n    audience: internal\n    aspect_ratio: "16:10"\n'
            "    resolution: [800, 500]\n"
            '  - id: recovering\n    type: publish\n    audience: internal\n    aspect_ratio: "4:3"\n'
            "    resolution: [800, 600]",
        )
    )
    clock = RuntimeClock(at(10, 8))
    canonical_calls = []
    render_calls = []
    received = []
    canonical = preparation.resolve_canonical_presentation
    render = preparation._prepare_daily_images_for_specification

    def resolve(*args, **kwargs):
        canonical_calls.append(1)
        return canonical(*args, **kwargs)

    def render_variant(snapshot, stages, config, specification, *args, **kwargs):
        render_calls.append(specification.requested_output_size)
        if specification.requested_output_size == (800, 600) and render_calls.count((800, 600)) == 1:
            raise preparation.DailyImagePreparationError("variant temporarily unavailable")
        return render(snapshot, stages, config, specification, *args, **kwargs)

    class Backend:
        def publish(self, destination, image):
            received.append(destination.identifier)

        def close(self):
            pass

    monkeypatch.setattr(preparation, "resolve_canonical_presentation", resolve)
    monkeypatch.setattr(preparation, "_prepare_daily_images_for_specification", render_variant)
    waits = 0

    def wait(deadline, shutdown, **kwargs):
        nonlocal waits
        waits += 1
        if waits == 1:
            clock.elapsed += 1
            clock.now += timedelta(seconds=1)
        else:
            shutdown.set()
        return shutdown.is_set()

    run_continuously(
        workspace,
        clock,
        monkeypatch,
        backend_factory=lambda _: Backend(),
        scheduling_wait=wait,
        await_publication_before_scheduling=True,
    )

    assert canonical_calls == [1]
    assert render_calls.count((800, 500)) == 1
    assert render_calls.count((800, 600)) == 2
    assert received == ["healthy", "recovering"]
    assert not workspace.state.exists() and not workspace.history.exists()


def test_startup_publishes_healthy_fallback_variant_when_another_fails(workspace: Workspace, monkeypatch) -> None:
    workspace.entry("special", 'eligibility:\n  - month: 4\nquotations:\n  - "Later"\n')
    workspace.config.write_text(
        workspace.config.read_text().replace(
            '  - id: epaper\n    type: "waveshare-13in3-e"\n    audience: "internal"',
            '  - id: healthy\n    type: publish\n    audience: internal\n    aspect_ratio: "16:10"\n'
            "    resolution: [800, 500]\n"
            '  - id: broken\n    type: publish\n    audience: internal\n    aspect_ratio: "4:3"\n'
            "    resolution: [800, 600]",
        )
    )
    render = preparation._prepare_daily_images_for_specification

    def render_variant(snapshot, stages, config, specification, *args, **kwargs):
        if specification.requested_output_size == (800, 600):
            raise preparation.DailyImagePreparationError("variant unavailable")
        return render(snapshot, stages, config, specification, *args, **kwargs)

    monkeypatch.setattr(preparation, "_prepare_daily_images_for_specification", render_variant)
    result, display = workspace.run(at(10, 8))

    assert result is None
    assert display.sizes == [(800, 500)]
    assert not workspace.state.exists() and not workspace.history.exists()


def test_fallback_publishes_audience_qr_variants_as_transient_filesystem_datasets(
    workspace: Workspace, tmp_path: Path, monkeypatch
) -> None:
    workspace.entry("special", 'eligibility:\n  - month: 4\nquotations:\n  - "Later"\n')
    config = yaml.safe_load(workspace.config.read_text(encoding="utf-8"))
    config["destinations"] = [
        {
            "id": "external",
            "type": "publish",
            "audience": "external",
            "aspect_ratio": "16:10",
            "resolution": [800, 500],
        },
        {
            "id": "internal",
            "type": "publish",
            "audience": "internal",
            "aspect_ratio": "16:10",
            "resolution": [800, 500],
        },
    ]
    config["presentation"]["qr"] = {
        "external": "external fallback payload",
        "internal": "internal fallback payload",
    }
    workspace.config.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    store = PublicationStore(
        tmp_path / "publications",
        protected_paths=(workspace.config, workspace.content, workspace.state.parent, workspace.artifacts),
    )
    prepared_images = {}
    prepare_variant = preparation._prepare_daily_images_for_specification

    def capture_variant(snapshot, stages, configuration, specification, choices, overrides, key, **kwargs):
        images = prepare_variant(snapshot, stages, configuration, specification, choices, overrides, key, **kwargs)
        payload = getattr(key, "qr_payload", None)
        if payload is not None:
            prepared_images[payload] = images[0].copy()
        return images

    monkeypatch.setattr(preparation, "_prepare_daily_images_for_specification", capture_variant)
    state, _display = workspace.run(
        at(10, 8),
        backend_factory=lambda _configuration: publication_backend.FilesystemPublicationDisplayBackend(store),
    )

    try:
        assert state is None
        assert set(prepared_images) == {"external fallback payload", "internal fallback payload"}
        datasets = {identifier: store.read_current(identifier) for identifier in ("external", "internal")}
        for identifier, payload in (
            ("external", "external fallback payload"),
            ("internal", "internal fallback payload"),
        ):
            dataset = datasets[identifier]
            assert set(dataset.metadata) == {"schema_version", "publication"}
            assert dataset.metadata["publication"]["type"] == "transient"
            assert dataset.metadata["publication"]["destination_id"] == identifier
            with Image.open(io.BytesIO(dataset.image)) as delivered:
                with ImageChops.difference(delivered, prepared_images[payload]) as difference:
                    assert difference.getbbox() is None
        with ImageChops.difference(
            prepared_images["external fallback payload"], prepared_images["internal fallback payload"]
        ) as difference:
            assert difference.getbbox() is not None
        assert not workspace.state.exists()
        assert not workspace.history.exists()
        assert not workspace.state.with_name("publication.json").exists()
        assert not workspace.artifacts.exists()
    finally:
        for image in prepared_images.values():
            image.close()


def _configure_publish_qr_destinations(workspace: Workspace, payloads: dict[str, str]) -> None:
    config = yaml.safe_load(workspace.config.read_text(encoding="utf-8"))
    config["destinations"] = [
        {
            "id": identifier,
            "type": "publish",
            "audience": identifier,
            "aspect_ratio": "16:10",
            "resolution": [800, 500],
        }
        for identifier in payloads
    ]
    config["presentation"]["qr"] = payloads
    workspace.config.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")


def _snapshot_files(directory: Path) -> dict[Path, bytes]:
    if not directory.exists():
        return {}
    return {path.relative_to(directory): path.read_bytes() for path in directory.rglob("*") if path.is_file()}


def test_fallback_recovers_only_failed_same_geometry_qr_variant_without_mutating_committed_artifacts(
    workspace: Workspace, tmp_path: Path, monkeypatch
) -> None:
    ordinary(workspace, "Committed quotation.")
    _configure_publish_qr_destinations(
        workspace,
        {"external": "external committed payload", "internal": "internal committed payload"},
    )
    store = PublicationStore(
        tmp_path / "publications",
        protected_paths=(workspace.config, workspace.content, workspace.state.parent, workspace.artifacts),
    )
    committed, _ = workspace.run(
        at(9, 8),
        backend_factory=lambda _configuration: publication_backend.FilesystemPublicationDisplayBackend(store),
    )
    assert committed.snapshot.display_date.day == 9
    previous_datasets = {identifier: store.read_current(identifier) for identifier in ("external", "internal")}
    assert all(dataset.metadata["publication"]["type"] == "scheduled" for dataset in previous_datasets.values())
    original_state_files = _snapshot_files(workspace.state.parent)
    original_artifacts = _snapshot_files(workspace.artifacts)
    assert (workspace.state.parent / "publication.json").is_file()
    assert original_artifacts

    for path in workspace.content.iterdir():
        path.unlink()
    workspace.entry("special", 'eligibility:\n  - month: 3\n    day: 11\nquotations:\n  - "Tomorrow"\n')

    clock = RuntimeClock(at(10, 8))
    failed_payload = "internal committed payload"
    attempts: dict[str, int] = {}
    rendered = {}
    canonical_calls = []
    first_external_dataset = None
    render = preparation._prepare_daily_images_for_specification
    resolve = preparation.resolve_canonical_presentation

    def resolve_canonical(*args, **kwargs):
        canonical_calls.append(1)
        return resolve(*args, **kwargs)

    def render_variant(snapshot, stages, config, specification, choices, overrides, key, **kwargs):
        if isinstance(snapshot, preparation._UncommittedLiteraryContent):
            payload = getattr(key, "qr_payload", None)
            attempts[payload] = attempts.get(payload, 0) + 1
            if payload == failed_payload and attempts[payload] == 1:
                raise preparation.DailyImagePreparationError("temporary fallback variant failure")
            images = render(snapshot, stages, config, specification, choices, overrides, key, **kwargs)
            rendered[payload] = images[0].copy()
            return images
        return render(snapshot, stages, config, specification, choices, overrides, key, **kwargs)

    monkeypatch.setattr(preparation, "resolve_canonical_presentation", resolve_canonical)
    monkeypatch.setattr(preparation, "_prepare_daily_images_for_specification", render_variant)
    waits = 0

    def wait(deadline, shutdown, **kwargs):
        nonlocal first_external_dataset, waits
        waits += 1
        assert _snapshot_files(workspace.state.parent) == original_state_files
        assert _snapshot_files(workspace.artifacts) == original_artifacts
        if waits == 1:
            assert attempts == {
                "external committed payload": 1,
                failed_payload: 1,
            }
            external = store.read_current("external")
            internal = store.read_current("internal")
            first_external_dataset = external
            assert external.metadata["publication"]["type"] == "transient"
            assert internal.metadata == previous_datasets["internal"].metadata
            assert internal.image == previous_datasets["internal"].image
            with Image.open(io.BytesIO(external.image)) as delivered:
                with ImageChops.difference(delivered, rendered["external committed payload"]) as difference:
                    assert difference.getbbox() is None
            clock.elapsed += 1
            clock.now += timedelta(seconds=1)
        else:
            assert waits == 2
            assert attempts == {
                "external committed payload": 1,
                failed_payload: 2,
            }
            for identifier, payload in (
                ("external", "external committed payload"),
                ("internal", failed_payload),
            ):
                dataset = store.read_current(identifier)
                assert dataset.metadata["publication"]["type"] == "transient"
                assert dataset.metadata["publication"]["destination_id"] == identifier
                with Image.open(io.BytesIO(dataset.image)) as delivered:
                    with ImageChops.difference(delivered, rendered[payload]) as difference:
                        assert difference.getbbox() is None
            assert first_external_dataset is not None
            external = store.read_current("external")
            assert external.metadata == first_external_dataset.metadata
            assert external.image == first_external_dataset.image
            shutdown.set()
        return shutdown.is_set()

    run_continuously(
        workspace,
        clock,
        monkeypatch,
        backend_factory=lambda _configuration: publication_backend.FilesystemPublicationDisplayBackend(store),
        scheduling_wait=wait,
        await_publication_before_scheduling=True,
    )

    try:
        assert workspace.load().snapshot.display_date.day == 9
        assert canonical_calls == [1]
        assert waits == 2
        assert _snapshot_files(workspace.state.parent) == original_state_files
        assert _snapshot_files(workspace.artifacts) == original_artifacts
    finally:
        for image in rendered.values():
            image.close()


def test_fallback_shares_actual_raster_for_identical_effective_qr_requirements(
    workspace: Workspace, monkeypatch
) -> None:
    workspace.entry("special", 'eligibility:\n  - month: 4\nquotations:\n  - "Later"\n')
    _configure_publish_qr_destinations(
        workspace,
        {"external": "shared payload", "internal": "shared payload"},
    )
    prepared = {}
    render = preparation._prepare_daily_images_for_specification

    def capture_variant(snapshot, stages, config, specification, choices, overrides, key, **kwargs):
        images = render(snapshot, stages, config, specification, choices, overrides, key, **kwargs)
        if isinstance(snapshot, preparation._UncommittedLiteraryContent):
            prepared[getattr(key, "qr_payload", None)] = images[0].copy()
        return images

    class Backend:
        def __init__(self):
            self.received = {}
            self.received_references = {}

        def publish(self, destination, image):
            self.received[destination.identifier] = image.copy()
            self.received_references[destination.identifier] = image

        def close(self):
            pass

    backend = Backend()
    monkeypatch.setattr(preparation, "_prepare_daily_images_for_specification", capture_variant)
    result, _ = workspace.run(at(10, 8), backend_factory=lambda _configuration: backend)

    try:
        assert result is None
        assert set(prepared) == {"shared payload"}
        assert set(backend.received) == {"external", "internal"}
        assert backend.received_references["external"] is backend.received_references["internal"]
        with ImageChops.difference(backend.received["external"], prepared["shared payload"]) as difference:
            assert difference.getbbox() is None
    finally:
        for image in prepared.values():
            image.close()
        for image in backend.received.values():
            image.close()


def test_missing_fallback_variant_does_not_block_external_transient(workspace: Workspace) -> None:
    workspace.config.write_text(
        workspace.config.read_text().replace(
            '  - id: epaper\n    type: "waveshare-13in3-e"\n    audience: "internal"',
            '  - id: healthy\n    type: publish\n    audience: internal\n    aspect_ratio: "16:10"\n'
            "    resolution: [800, 500]\n"
            '  - id: broken\n    type: publish\n    audience: internal\n    aspect_ratio: "4:3"\n'
            "    resolution: [800, 600]",
        )
    )
    configuration = application.load_application_config(workspace.config)
    outputs = configuration.display_backends[0].outputs

    class Backend:
        def publish(self, destination, image):
            pass

        def close(self):
            pass

    coordinator = application.DisplayPublicationCoordinator(configuration.display_backends, lambda _: Backend())
    try:
        identity = (-1, at(10, 8).date().toordinal())
        healthy, broken = outputs
        coordinator.publish_transient_presentation(
            identity, {healthy.prepared_image_key: Image.new("RGB", (800, 500))}, allow_missing=True
        )
        assert coordinator.wait_for_publication(identity, timeout=2)
        assert coordinator.publication_results(identity)["broken"][1] is not None
        result = coordinator.publish_transient(
            "broken",
            {"broken": broken.output_specification},
            {broken.output_specification: Image.new("RGB", (800, 600))},
        ).wait(2)
        assert result.status is application.PublicationStatus.SUCCEEDED
    finally:
        coordinator.close()


def test_partial_fallback_retry_does_not_revive_unavailable_destination(workspace: Workspace, monkeypatch) -> None:
    workspace.config.write_text(
        workspace.config.read_text().replace(
            '  - id: epaper\n    type: "waveshare-13in3-e"\n    audience: "internal"',
            '  - id: unavailable\n    type: publish\n    audience: internal\n    aspect_ratio: "16:10"\n'
            "    resolution: [800, 500]\n"
            '  - id: recovering\n    type: publish\n    audience: internal\n    aspect_ratio: "4:3"\n'
            "    resolution: [800, 600]",
        )
    )
    configuration = application.load_application_config(workspace.config)
    unavailable, recovering = configuration.display_backends[0].outputs
    initializations = 0

    class Backend:
        def publish(self, destination, image):
            pass

        def close(self):
            pass

    def factory(_configuration):
        nonlocal initializations
        initializations += 1
        if initializations == 1:
            raise DisplayBackendInitializationError("initialization failed", recoverable=True)
        return Backend()

    monkeypatch.setattr(coordinator_module, "_MAX_RETRY_ATTEMPTS", 1)
    coordinator = application.DisplayPublicationCoordinator(configuration.display_backends, factory)
    try:
        identity = (-1, at(10, 8).date().toordinal())
        coordinator.publish_transient_presentation(
            identity, {unavailable.prepared_image_key: Image.new("RGB", (800, 500))}, allow_missing=True
        )
        assert not coordinator.wait_for_publication(identity, timeout=2)
        assert coordinator._states["unavailable"].terminal
        assert coordinator._states["unavailable"].pending is None

        coordinator.publish_transient_presentation(
            identity, {recovering.prepared_image_key: Image.new("RGB", (800, 600))}, allow_missing=True
        )
        assert coordinator.wait_for_publication(identity, timeout=2)
        assert coordinator._states["unavailable"].terminal
        assert coordinator._states["unavailable"].pending is None
        result = coordinator.publish_transient(
            "recovering",
            {"recovering": recovering.output_specification},
            {recovering.output_specification: Image.new("RGB", (800, 600))},
        ).wait(2)
        assert result.status is application.PublicationStatus.SUCCEEDED
    finally:
        coordinator.close()


def test_terminal_destination_missing_from_fallback_can_later_recover(workspace: Workspace, monkeypatch) -> None:
    workspace.config.write_text(
        workspace.config.read_text().replace(
            '  - id: epaper\n    type: "waveshare-13in3-e"\n    audience: "internal"',
            '  - id: first\n    type: publish\n    audience: internal\n    aspect_ratio: "16:10"\n'
            "    resolution: [800, 500]\n"
            '  - id: second\n    type: publish\n    audience: internal\n    aspect_ratio: "4:3"\n'
            "    resolution: [800, 600]",
        )
    )
    configuration = application.load_application_config(workspace.config)
    first, second = configuration.display_backends[0].outputs
    initializations = 0
    received = []

    class Backend:
        def publish(self, destination, image):
            received.append(destination.identifier)

        def close(self):
            pass

    def factory(_configuration):
        nonlocal initializations
        initializations += 1
        if initializations == 1:
            raise DisplayBackendInitializationError("initialization failed", recoverable=True)
        return Backend()

    monkeypatch.setattr(coordinator_module, "_MAX_RETRY_ATTEMPTS", 1)
    coordinator = application.DisplayPublicationCoordinator(configuration.display_backends, factory)
    try:
        coordinator.publish_transient_presentation(
            (-1, 1), {first.prepared_image_key: Image.new("RGB", (800, 500))}, allow_missing=True
        )
        assert not coordinator.wait_for_publication((-1, 1), timeout=2)
        assert coordinator._states["second"].terminal
        coordinator.clear_desired()
        coordinator.publish_transient_presentation(
            (-1, 2), {first.prepared_image_key: Image.new("RGB", (800, 500))}, allow_missing=True
        )
        assert coordinator.wait_for_publication((-1, 2), timeout=2)
        assert coordinator._states["second"].preparation_error is not None
        coordinator.publish_transient_presentation(
            (-1, 2), {second.prepared_image_key: Image.new("RGB", (800, 600))}, allow_missing=True
        )
        assert coordinator.wait_for_publication((-1, 2), timeout=2)
        assert received == ["first", "second"]
    finally:
        coordinator.close()


@pytest.mark.parametrize("failure", ["initialization", "publication"])
def test_transient_recovery_after_lost_fallback_does_not_block_shared_backend(workspace, monkeypatch, failure):
    workspace.config.write_text(
        workspace.config.read_text().replace(
            '  - id: epaper\n    type: "waveshare-13in3-e"\n    audience: "internal"',
            '  - id: first\n    type: publish\n    audience: internal\n    aspect_ratio: "16:10"\n'
            "    resolution: [800, 500]\n"
            '  - id: second\n    type: publish\n    audience: internal\n    aspect_ratio: "4:3"\n'
            "    resolution: [800, 600]",
        )
    )
    configuration = application.load_application_config(workspace.config)
    first, second = configuration.display_backends[0].outputs
    initializations = 0
    failed_publications = 0

    class Backend:
        def publish(self, destination, image):
            nonlocal failed_publications
            if failure == "publication" and destination.identifier == "first" and not failed_publications:
                failed_publications += 1
                raise DisplayBackendUpdateError("publication failed", recoverable=True)

        def close(self):
            pass

    def factory(_configuration):
        nonlocal initializations
        initializations += 1
        if failure == "initialization" and initializations == 1:
            raise DisplayBackendInitializationError("initialization failed", recoverable=True)
        return Backend()

    monkeypatch.setattr(coordinator_module, "_MAX_RETRY_ATTEMPTS", 1)
    coordinator = application.DisplayPublicationCoordinator(configuration.display_backends, factory)
    try:
        identity = (-1, at(10, 8).date().toordinal())
        coordinator.publish_transient_presentation(
            identity,
            {
                first.prepared_image_key: Image.new("RGB", (800, 500)),
                second.prepared_image_key: Image.new("RGB", (800, 600)),
            },
            allow_missing=True,
        )
        coordinator.wait_for_publication(identity, timeout=2)
        assert coordinator._states["first"].terminal
        assert coordinator._states["first"].pending is None
        assert coordinator._states["first"].preparation_error is not None
        for output in (first, second):
            result = coordinator.publish_transient(
                output.identifier,
                {output.identifier: output.output_specification},
                {output.output_specification: Image.new("RGB", output.output_specification.requested_output_size)},
            ).wait(2)
            assert result.status is application.PublicationStatus.SUCCEEDED
        assert coordinator._states["first"].preparation_error is not None
    finally:
        coordinator.close()


def test_older_terminal_failure_marks_queued_fallback_lost(workspace: Workspace, monkeypatch) -> None:
    configuration = application.load_application_config(workspace.config)
    output = configuration.display_backends[0].outputs[0]
    started = Event()
    release = Event()
    calls = 0

    class Backend:
        def publish(self, destination, image):
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                assert release.wait(2)
                raise DisplayBackendUpdateError("older presentation failed", recoverable=True)

        def close(self):
            pass

    monkeypatch.setattr(coordinator_module, "_MAX_RETRY_ATTEMPTS", 1)
    coordinator = application.DisplayPublicationCoordinator(configuration.display_backends, lambda _: Backend())
    try:
        specification = output.output_specification
        image_size = specification.requested_output_size
        coordinator.publish_transient_presentation((0, -1), {output.prepared_image_key: Image.new("RGB", image_size)})
        assert started.wait(2)
        coordinator.publish_transient_presentation(
            (-1, 1), {output.prepared_image_key: Image.new("RGB", image_size)}, allow_missing=True
        )
        release.set()
        assert not coordinator.wait_for_publication((-1, 1), timeout=2)
        assert coordinator._states[output.identifier].preparation_error is not None
        for _ in range(2):
            result = coordinator.publish_transient(
                output.identifier,
                {output.identifier: specification},
                {specification: Image.new("RGB", image_size)},
            ).wait(2)
            assert result.status is application.PublicationStatus.SUCCEEDED
    finally:
        release.set()
        coordinator.close()


def test_invalid_reveal_request_warns_preserves_state_and_continues(workspace: Workspace, monkeypatch, caplog) -> None:
    ordinary(workspace)
    workspace.run(at(10, 8))
    state_before = workspace.state.read_bytes()
    checkpoint = workspace.state.with_name("publication.json")
    checkpoint_before = checkpoint.read_bytes()
    clock = RuntimeClock(at(10, 13))

    def reject_progress(store, revision, stage):
        raise ValueError(f"stage {stage} is invalid")

    monkeypatch.setattr(application.PersistentStateStore, "advance_reveal_progress", reject_progress)
    presentations, _, _ = run_continuously(workspace, clock, monkeypatch)

    assert presentations == [(1, 0)]
    assert workspace.state.read_bytes() == state_before
    assert checkpoint.read_bytes() == checkpoint_before
    assert "Invalid requested reveal stage" in caplog.text


def test_startup_rejected_reveal_request_presents_committed_stage(workspace: Workspace, monkeypatch, caplog) -> None:
    ordinary(workspace)
    workspace.run(at(10, 8))
    state_before = workspace.state.read_bytes()
    checkpoint = workspace.state.with_name("publication.json")
    checkpoint_before = checkpoint.read_bytes()
    loaded_stages = []
    load_variants = application._load_stage_variants
    evaluate = application.evaluate_scheduling

    def invalid_decision(current_time, configuration, state):
        decision = evaluate(current_time, configuration, state)
        if state is not None and decision.required_reveal_stage is not None:
            return replace(decision, required_reveal_stage=len(state.snapshot.resolved_reveal_stages))
        return decision

    def record_stage(artifacts, keys, stage):
        loaded_stages.append(stage)
        return load_variants(artifacts, keys, stage)

    monkeypatch.setattr(application, "evaluate_scheduling", invalid_decision)
    monkeypatch.setattr(application, "_load_stage_variants", record_stage)
    result, display = workspace.run(at(10, 13))

    assert result.highest_reveal_stage == 0
    assert loaded_stages == [0]
    assert len(display.images) == 1
    assert workspace.state.read_bytes() == state_before
    assert checkpoint.read_bytes() == checkpoint_before
    assert "Invalid requested reveal stage" in caplog.text


def test_post_commit_checkpoint_failure_does_not_repeat_selection(workspace: Workspace, monkeypatch, caplog) -> None:
    ordinary(workspace)
    original = application.CheckpointStore.initialize
    calls = 0

    def fail_once(store, state, qr):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise application.CheckpointError("injected post-commit failure")
        return original(store, state, qr)

    monkeypatch.setattr(application.CheckpointStore, "initialize", fail_once)
    result, _ = workspace.run(at(10, 8), retries=1)

    assert result.revision == 1
    assert workspace.load().revision == 1
    assert len(workspace.history_records()) == 1
    assert calls == 1
    assert "cannot persist content checkpoint" in caplog.text
