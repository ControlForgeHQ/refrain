from __future__ import annotations

import errno
import json
import shutil
import time
from pathlib import Path
from random import Random
from threading import Event, Thread, current_thread

import pytest
import yaml
from PIL import Image
from test_application import Workspace, at, ordinary

import refrain.application as application
import refrain.display.coordinator as coordinator_module
import refrain.recovery as recovery
from refrain import DailyImagePreparationError
from refrain.config import DisplayBackendConfiguration, DisplayOutputConfiguration
from refrain.display import DisplayBackendUpdateError
from refrain.display.coordinator import (
    DisplayPublicationCoordinator,
    PublicationOperation,
    PublicationResult,
    PublicationStatus,
)
from refrain.geometry import ResolvedOutputSpecification
from refrain.publication_storage import PublicationStorageError, PublicationStore
from refrain.runtime_control import RuntimeControlClient


@pytest.mark.parametrize("removal_fails", [False, True])
def test_repeated_final_path_failure_cleans_obsolete_cache_and_preserves_healthy_group(
    tmp_path, monkeypatch, caplog, removal_fails
):
    workspace = Workspace(tmp_path)
    ordinary(workspace)
    config = yaml.safe_load(workspace.config.read_text(encoding="utf-8"))
    healthy = {
        "id": "healthy",
        "type": "publish",
        "audience": "internal",
        "aspect_ratio": "16:9",
        "resolution": [640, 360],
    }
    config["destinations"] = [healthy, {**healthy, "id": "affected", "resolution": [800, 450]}]
    config["storage"] = {"publish": str(tmp_path / "published")}
    workspace.config.write_text(yaml.safe_dump(config), encoding="utf-8")
    configuration = application.load_application_config(workspace.config)
    publications = PublicationStore.from_configuration(configuration)
    shutdown, wake, failing = Event(), Event(), Event()
    failing.set()
    errors, failed_paths, failed_removals = [], [], []
    original_open, original_rmtree = Path.open, shutil.rmtree

    def fail_final_stage(path, *args, **kwargs):
        if (
            failing.is_set()
            and path.name == "stage-0.png"
            and path.parent.name == "variant-16-9-800x450"
            and path.parent.parent.name.startswith("images-")
        ):
            failed_paths.append(path)
            error = FileNotFoundError(errno.ENOENT, "controlled final-path access failure", str(path))
            error.winerror = 3
            raise error
        return original_open(path, *args, **kwargs)

    def fail_removal(path, *args, **kwargs):
        path = Path(path)
        if failing.is_set() and removal_fails and path.name == "variant-16-9-800x450":
            failed_removals.append(path)
            raise PermissionError(errno.EACCES, "controlled payload deletion failure", str(path))
        return original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_final_stage)
    monkeypatch.setattr(shutil, "rmtree", fail_removal)

    def wait_for_schedule(_deadline, _event, **_kwargs):
        wake.wait(0.1)
        wake.clear()
        return shutdown.is_set()

    def run():
        try:
            application.run_application(
                configuration,
                workspace.state,
                workspace.artifacts,
                history_path=workspace.history,
                shutdown_event=shutdown,
                random_source=Random(1),
                wall_clock=lambda: at(10, 7),
                scheduling_wait=wait_for_schedule,
            )
        except BaseException as error:
            errors.append(error)

    def wait_for(predicate):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if errors:
                raise errors[0]
            try:
                result = predicate()
            except PublicationStorageError:
                result = None
            if result:
                return result
            time.sleep(0.02)
        pytest.fail("resident did not reach the expected recovery state")

    thread = Thread(target=run, daemon=True)
    thread.start()
    try:
        first = wait_for(lambda: publications.read_current("healthy"))
        wait_for(lambda: len(failed_paths) >= 1)
        healthy_payload = next(workspace.artifacts.glob("revision-1/group-*/images-*/variant-16-9-640x360")).parent
        healthy_bytes = {path.name: path.read_bytes() for path in (healthy_payload / "variant-16-9-640x360").iterdir()}
        obsolete = healthy_payload.parent / ("images-" + "f" * 32)
        shutil.copytree(healthy_payload, obsolete)
        state = workspace.state.read_bytes()
        checkpoint = workspace.state.with_name("publication.json").read_bytes()
        history = workspace.history.read_bytes()

        if removal_fails:
            wait_for(
                lambda: len(failed_removals) >= 4
                and "cannot remove unfinished prepared-image payload" in caplog.text
                and not obsolete.exists()
            )
            assert len(failed_paths) == 1
            unfinished = failed_paths[0].parent.parent
            assert list(unfinished.parent.glob("images-*")) == [unfinished]
            assert (unfinished / "manifest.json").is_file()
            assert str(unfinished) in caplog.text
            assert "cannot remove unfinished prepared-image payload" in caplog.text
            assert "controlled payload deletion failure" in caplog.text
        else:
            wait_for(
                lambda: len(failed_paths) >= 3
                and all(str(path) in caplog.text for path in failed_paths[:3])
                and not obsolete.exists()
                and not failed_paths[2].parent.parent.exists()
            )
            assert all(str(path) in caplog.text for path in failed_paths[:3])
        assert "cannot access prepared stage" in caplog.text
        affected_group = failed_paths[-1].parent.parent.parent
        assert len(list(affected_group.glob("images-*"))) == int(removal_fails)
        assert {path.name: path.read_bytes() for path in (healthy_payload / "variant-16-9-640x360").iterdir()} == (
            healthy_bytes
        )
        assert publications.read_current("healthy").manifest.publication_id == first.manifest.publication_id
        assert workspace.state.read_bytes() == state
        assert workspace.state.with_name("publication.json").read_bytes() == checkpoint
        assert workspace.history.read_bytes() == history

        failing.clear()
        wake.set()
        recovered = wait_for(lambda: publications.read_current("affected"))
        assert recovered.metadata["publication"]["destination_id"] == "affected"
        assert len(list(affected_group.glob("images-*"))) == 1
        assert publications.read_current("healthy").manifest.publication_id == first.manifest.publication_id
        assert workspace.state.read_bytes() == state
        assert workspace.state.with_name("publication.json").read_bytes() == checkpoint
        assert workspace.history.read_bytes() == history
    finally:
        shutdown.set()
        wake.set()
        thread.join(30)
        assert not thread.is_alive()
        assert not errors


@pytest.mark.parametrize("failed_first", [False, True])
@pytest.mark.parametrize("busy_refresh_recovers", [False, True])
def test_scheduled_group_failure_isolated_until_current_stage_recovers(
    tmp_path, monkeypatch, failed_first, busy_refresh_recovers
):
    workspace = Workspace(tmp_path)
    ordinary(workspace)
    config = yaml.safe_load(workspace.config.read_text(encoding="utf-8"))
    healthy = {
        "id": "healthy",
        "type": "publish",
        "audience": "internal",
        "aspect_ratio": "16:9",
        "resolution": [640, 360],
    }
    affected = {**healthy, "id": "affected", "resolution": [800, 450]}
    config["destinations"] = [affected, healthy] if failed_first else [healthy, affected]
    config["storage"] = {"publish": str(tmp_path / "published")}
    workspace.config.write_text(yaml.safe_dump(config), encoding="utf-8")
    configuration = application.load_application_config(workspace.config)
    publications = PublicationStore.from_configuration(configuration)
    metadata = tmp_path / "control" / "endpoint.json"
    shutdown, wake, failing = Event(), Event(), Event()
    refresh_can_recover, reject_refresh = Event(), Event()
    failing.set()
    clock = [at(10, 7)]
    errors = []
    generated = []
    coordinators = []
    recover = application.recover_prepared_daily_images
    prepare = recovery.prepare_daily_images
    coordinator_factory = application.DisplayPublicationCoordinator

    class Coordinator(coordinator_factory):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            coordinators.append(self)

        def force_scheduled_publication_with_metadata(self, identity, images, metadata, **kwargs):
            if reject_refresh.is_set():
                self._close_images(images)
                return PublicationOperation(PublicationResult(PublicationStatus.BUSY, {}), done=True)
            return super().force_scheduled_publication_with_metadata(identity, images, metadata, **kwargs)

    def recover_group(state, store, stages, config, keys, **kwargs):
        key = keys[0]
        specification = getattr(key, "output_specification", key)
        if (
            specification.requested_output_size == (800, 450)
            and failing.is_set()
            and not (refresh_can_recover.is_set() and current_thread().name == "refrain-control-request")
        ):
            raise DailyImagePreparationError("controlled group failure")
        return recover(state, store, stages, config, keys, **kwargs)

    def prepare_group(snapshot, stages, config, keys, **kwargs):
        generated.extend(keys)
        return prepare(snapshot, stages, config, keys, **kwargs)

    monkeypatch.setattr(application, "recover_prepared_daily_images", recover_group)
    monkeypatch.setattr(recovery, "prepare_daily_images", prepare_group)
    monkeypatch.setattr(application, "DisplayPublicationCoordinator", Coordinator)

    def wait_for_schedule(_deadline, _event, **_kwargs):
        wake.wait(0.1)
        wake.clear()
        return shutdown.is_set()

    def run():
        try:
            application.run_application(
                configuration,
                workspace.state,
                workspace.artifacts,
                history_path=workspace.history,
                shutdown_event=shutdown,
                random_source=Random(1),
                wall_clock=lambda: clock[0],
                scheduling_wait=wait_for_schedule,
                control_metadata_path=metadata,
            )
        except BaseException as error:
            errors.append(error)

    def wait_for(predicate):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if errors:
                raise errors[0]
            try:
                result = predicate()
            except PublicationStorageError:
                result = None
            if result:
                return result
            time.sleep(0.02)
        pytest.fail("resident did not reach the expected publication")

    def published_stage(destination, source, attribution):
        dataset = publications.read_current(destination)
        visibility = dataset.metadata["content"]["reveal_stage"]
        return dataset if visibility == {"quotation": True, "source": source, "attribution": attribution} else None

    thread = Thread(target=run, daemon=True)
    thread.start()
    try:
        first = wait_for(lambda: published_stage("healthy", False, False))
        wait_for(lambda: coordinators[0].acknowledgements["healthy"] == (1, 0))
        assert coordinators[0].acknowledgements["affected"] is None
        assert metadata.exists()
        with pytest.raises(PublicationStorageError):
            publications.read_current("affected")
        before_state = workspace.load()
        before_history = workspace.history.read_bytes()
        before_checkpoint = json.loads(workspace.state.with_name("publication.json").read_text())
        before_generated = tuple(generated)
        assert len(before_generated) == 1

        assert RuntimeControlClient(metadata).refresh().status.value == "failed"
        assert publications.read_current("healthy").manifest.publication_id == first.manifest.publication_id
        with pytest.raises(PublicationStorageError):
            publications.read_current("affected")

        clock[0] = at(10, 13)
        wake.set()
        second = wait_for(lambda: published_stage("healthy", True, False))
        wait_for(lambda: coordinators[0].acknowledgements["healthy"] == (1, 1))
        assert coordinators[0].acknowledgements["affected"] is None
        assert second.manifest.publication_id != first.manifest.publication_id
        assert workspace.load().highest_reveal_stage == 1
        assert tuple(generated) == before_generated

        clock[0] = at(10, 19)
        wake.set()
        final = wait_for(lambda: published_stage("healthy", True, True))
        wait_for(lambda: coordinators[0].acknowledgements["healthy"] == (1, 2))
        assert workspace.load().highest_reveal_stage == 2
        if busy_refresh_recovers:
            refresh_can_recover.set()
            reject_refresh.set()
            assert RuntimeControlClient(metadata).refresh().status.value == "busy"
            reject_refresh.clear()
        failing.clear()
        wake.set()
        recovered = wait_for(lambda: published_stage("affected", True, True))
        wait_for(lambda: coordinators[0].acknowledgements["affected"] == (1, 2))
        assert publications.read_current("healthy").manifest.publication_id == final.manifest.publication_id
        assert recovered.metadata["publication"]["destination_id"] == "affected"
        after = workspace.load()
        assert after.revision == before_state.revision
        assert after.snapshot == before_state.snapshot
        assert after.repetition_history == before_state.repetition_history
        assert workspace.history.read_bytes() == before_history
        checkpoint = json.loads(workspace.state.with_name("publication.json").read_text())
        assert checkpoint["presentation"] == before_checkpoint["presentation"]
        assert checkpoint["content"]["reveal_stage"] == recovered.metadata["content"]["reveal_stage"]
        assert len(generated) == 2
        assert RuntimeControlClient(metadata).refresh().status.value == "succeeded"
    finally:
        shutdown.set()
        wake.set()
        thread.join(30)
        assert not thread.is_alive()
        assert not errors


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_scheduled_stage_load_failure_isolated_until_current_stage_recovers(tmp_path, monkeypatch, caplog, damage):
    workspace = Workspace(tmp_path)
    ordinary(workspace)
    config = yaml.safe_load(workspace.config.read_text(encoding="utf-8"))
    healthy = {
        "id": "healthy",
        "type": "publish",
        "audience": "internal",
        "aspect_ratio": "16:9",
        "resolution": [640, 360],
    }
    affected = {**healthy, "id": "affected", "resolution": [800, 450]}
    config["destinations"] = [healthy, affected]
    config["storage"] = {"publish": str(tmp_path / "published")}
    workspace.config.write_text(yaml.safe_dump(config), encoding="utf-8")
    configuration = application.load_application_config(workspace.config)
    publications = PublicationStore.from_configuration(configuration)
    shutdown, wake, failing, recovery_attempted = Event(), Event(), Event(), Event()
    clock = [at(10, 7)]
    errors, coordinators, generated = [], [], []
    variants = {}
    recover = application.recover_prepared_daily_images
    prepare = recovery.prepare_daily_images
    coordinator_factory = application.DisplayPublicationCoordinator

    class Coordinator(coordinator_factory):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            coordinators.append(self)

    def recover_group(state, store, stages, config, keys, **kwargs):
        key = keys[0]
        specification = getattr(key, "output_specification", key)
        if specification.requested_output_size == (800, 450) and failing.is_set():
            recovery_attempted.set()
            raise DailyImagePreparationError("controlled recovery failure")
        result = recover(state, store, stages, config, keys, **kwargs)
        variants[specification.requested_output_size] = result.variant_for(key)
        return result

    def prepare_group(snapshot, stages, config, keys, **kwargs):
        generated.extend(keys)
        return prepare(snapshot, stages, config, keys, **kwargs)

    monkeypatch.setattr(application, "recover_prepared_daily_images", recover_group)
    monkeypatch.setattr(recovery, "prepare_daily_images", prepare_group)
    monkeypatch.setattr(application, "DisplayPublicationCoordinator", Coordinator)

    def wait_for_schedule(_deadline, _event, **_kwargs):
        wake.wait(0.1)
        wake.clear()
        return shutdown.is_set()

    def run():
        try:
            application.run_application(
                configuration,
                workspace.state,
                workspace.artifacts,
                history_path=workspace.history,
                shutdown_event=shutdown,
                random_source=Random(1),
                wall_clock=lambda: clock[0],
                scheduling_wait=wait_for_schedule,
            )
        except BaseException as error:
            errors.append(error)

    def wait_for(predicate):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if errors:
                raise errors[0]
            try:
                result = predicate()
            except PublicationStorageError:
                result = None
            if result:
                return result
            time.sleep(0.02)
        pytest.fail("resident did not reach the expected publication")

    def published_stage(destination, source, attribution):
        dataset = publications.read_current(destination)
        visibility = dataset.metadata["content"]["reveal_stage"]
        return dataset if visibility == {"quotation": True, "source": source, "attribution": attribution} else None

    thread = Thread(target=run, daemon=True)
    thread.start()
    try:
        first_healthy = wait_for(lambda: published_stage("healthy", False, False))
        first_affected = wait_for(lambda: published_stage("affected", False, False))
        wait_for(lambda: coordinators[0].acknowledgements["healthy"] == (1, 0))
        wait_for(lambda: coordinators[0].acknowledgements["affected"] == (1, 0))
        assert set(variants) == {(640, 360), (800, 450)}
        assert len(generated) == 2
        healthy_variant = variants[(640, 360)]
        affected_variant = variants[(800, 450)]
        assert len(healthy_variant.stage_paths) == len(affected_variant.stage_paths) == 3
        healthy_directory = healthy_variant.stage_paths[0].parent
        healthy_files = {path.name: path.read_bytes() for path in healthy_directory.iterdir() if path.is_file()}
        before_state = workspace.load()
        before_history = workspace.history.read_bytes()
        before_checkpoint = json.loads(workspace.state.with_name("publication.json").read_text())

        failing.set()
        if damage == "missing":
            affected_variant.stage_paths[1].unlink()
        else:
            affected_variant.stage_paths[1].write_bytes(b"damaged stage")
        clock[0] = at(10, 13)
        wake.set()
        second = wait_for(lambda: published_stage("healthy", True, False))
        wait_for(lambda: coordinators[0].acknowledgements["healthy"] == (1, 1))
        wait_for(recovery_attempted.is_set)
        assert "Cannot load scheduled image" in caplog.text
        assert second.manifest.publication_id != first_healthy.manifest.publication_id
        assert publications.read_current("affected").manifest.publication_id == first_affected.manifest.publication_id
        assert coordinators[0].acknowledgements["affected"] == (1, 0)
        assert workspace.load().highest_reveal_stage == 1
        assert {path.name: path.read_bytes() for path in healthy_directory.iterdir() if path.is_file()} == healthy_files

        clock[0] = at(10, 19)
        wake.set()
        final = wait_for(lambda: published_stage("healthy", True, True))
        wait_for(lambda: coordinators[0].acknowledgements["healthy"] == (1, 2))
        assert publications.read_current("affected").manifest.publication_id == first_affected.manifest.publication_id
        assert coordinators[0].acknowledgements["affected"] == (1, 0)
        assert workspace.load().highest_reveal_stage == 2
        failing.clear()
        wake.set()
        recovered = wait_for(lambda: published_stage("affected", True, True))
        wait_for(lambda: coordinators[0].acknowledgements["affected"] == (1, 2))
        assert recovered.manifest.publication_id != first_affected.manifest.publication_id
        assert recovered.metadata["publication"]["destination_id"] == "affected"
        assert publications.read_current("healthy").manifest.publication_id == final.manifest.publication_id
        assert {path.name: path.read_bytes() for path in healthy_directory.iterdir() if path.is_file()} == healthy_files
        for stage in range(3):
            with healthy_variant.load_stage(stage) as image:
                assert image.size == (640, 360)
            healthy_variant.load_association(stage)
        assert len(generated) == 3
        after = workspace.load()
        assert after.revision == before_state.revision
        assert after.snapshot == before_state.snapshot
        assert after.repetition_history == before_state.repetition_history
        assert after.highest_reveal_stage == 2
        assert workspace.history.read_bytes() == before_history
        checkpoint = json.loads(workspace.state.with_name("publication.json").read_text())
        assert checkpoint["presentation"] == before_checkpoint["presentation"]
        assert checkpoint["content"]["reveal_stage"] == recovered.metadata["content"]["reveal_stage"]
    finally:
        shutdown.set()
        wake.set()
        thread.join(30)
        assert not thread.is_alive()
        assert not errors


def test_missing_group_retry_does_not_restart_exhausted_backend(monkeypatch):
    monkeypatch.setattr(coordinator_module, "_MAX_RETRY_ATTEMPTS", 1)
    first = ResolvedOutputSpecification("16:9", (16, 9))
    missing = ResolvedOutputSpecification("16:9", (32, 18))
    outputs = (
        DisplayOutputConfiguration("failed", first, audience="internal"),
        DisplayOutputConfiguration("missing", missing, audience="internal"),
    )
    attempts = []

    class Backend:
        def publish(self, destination, image):
            attempts.append(destination.identifier)
            raise DisplayBackendUpdateError("controlled backend failure")

        def close(self):
            pass

    coordinator = DisplayPublicationCoordinator(
        (DisplayBackendConfiguration("publish", outputs=outputs),), lambda _: Backend()
    )
    try:
        for _ in range(3):
            coordinator.publish_with_metadata(
                (1, 0), {first: Image.new("RGB", first.requested_output_size)}, {}, allow_missing=True
            )
            coordinator.wait_for_publication((1, 0), timeout=5)
        assert attempts == ["failed"]
        assert coordinator.publication_results((1, 0))["failed"] == (False, "controlled backend failure")
    finally:
        coordinator.close()
