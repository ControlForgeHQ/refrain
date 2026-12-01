from __future__ import annotations

import json
import time
from random import Random
from threading import Event, Thread

import pytest
import yaml
from test_application import Workspace, at, ordinary

import refrain.application as application
import refrain.recovery as recovery
from refrain import DailyImagePreparationError
from refrain.publication_storage import PublicationStorageError, PublicationStore
from refrain.runtime_control import RuntimeControlClient


@pytest.mark.parametrize("failed_first", [False, True])
def test_scheduled_group_failure_isolated_until_current_stage_recovers(tmp_path, monkeypatch, failed_first):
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

    def recover_group(state, store, stages, config, keys, **kwargs):
        key = keys[0]
        specification = getattr(key, "output_specification", key)
        if specification.requested_output_size == (800, 450) and failing.is_set():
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
