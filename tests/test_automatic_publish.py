import json
import logging
import os
import sqlite3
import subprocess
import threading
from contextlib import ExitStack
from dataclasses import replace
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import Mock, patch

import pytest

from storage_outage import storage_outage

from test_controller_work_window import configure_controller_night, controller_clock
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from mediaforce.encoding.archive_cleanup import clear_archive_cleanup_action
from mediaforce.advising.routing import default_advisor_routing
from mediaforce.library.item_facts import item_payload
from mediaforce.encoding.completed_runtime import list_completed_folders
from mediaforce.core.config import ConfigPaths, MediaforceConfig
from mediaforce.core.db import DBClient, open_db, reset_engine_cache
from mediaforce.core.db_tables import (
    encode_jobs, item_events, library_item_evidence_state, library_items, motion_keep_decisions, production_holds,
    staged_artifacts,
)
from mediaforce.core.models import ProbeSummary
from mediaforce.core.utils import file_fingerprint, timestamp
from mediaforce.encoding.delivery_lock import delivery_lock
from mediaforce.encoding.encode_queue import load_queue_state, save_queue_state
from mediaforce.encoding.production_holds import HOLD_WAITING, MODE_FOLDER
from mediaforce.encoding.staging import FINAL_SIZE_GOAL_CHECK, PromotionRestoreError, PromotionWaiting
from mediaforce.library.background_work import set_background_work_paused
from mediaforce.library.calculation_reuse import LibraryCalculations
from mediaforce.library.source_evidence import observe_file, record_generated_output
from mediaforce.library.motion_keep_state import library_item_ids_kept_original
from mediaforce.library.staged_validation import not_remade_blockers
from mediaforce.library.staged_integrity import staged_integrity_report
from mediaforce.library.workflow_state import build_folder_workflow_state
from mediaforce.ops import engine_runtime
from mediaforce.ops.engine_actions import EngineActions
from mediaforce.web import app as web_app
from mediaforce.encoding import automatic_publish as delivery
from mediaforce.encoding import size_held, staging
from mediaforce.encoding.size_held import _load_remake_row
from mediaforce.tuning.folder_tuning_advice import calibration_policy_hash
from mediaforce.encoding import folder_actions
from mediaforce.tuning.production_approval import EffectiveApproval, production_approval_contract


@pytest.fixture
def config(tmp_path: Path) -> Iterator[MediaforceConfig]:
    result = MediaforceConfig(
        raw={
            "validation": {},
            "media": {
                "source_roots": {key: str(tmp_path / "source" / key) for key in ("tv", "movies", "other")},
                "staging_root": str(tmp_path / "staging"),
                "archive_root": str(tmp_path / "archive"),
                "output_container": "mkv",
            },
        },
        paths=ConfigPaths(
            project_root=tmp_path,
            config_path=tmp_path / "config.toml",
            db_path=tmp_path / "state/library.sqlite3",
            run_manifest_dir=tmp_path / "runs",
            web_state_dir=tmp_path / "web",
            review_dir=tmp_path / "review",
            runtime_settings_path=tmp_path / "runtime.json",
            runtime_reservation_dir=tmp_path / "reservations",
        ),
    )
    with patch("mediaforce.encoding.automatic_publish.load_config", return_value=result):
        yield result
    reset_engine_cache()


def _approval() -> dict[str, Any]:
    state = {
        "mode": "sample",
        "policy": {"video": {"preset": 6}},
        "job_id": "sample",
        "accepted_sample_job_id": "sample",
        "accepted_at": timestamp(),
    }
    state["accepted_policy_hash"] = calibration_policy_hash(state)
    return state


def _stage(
    config: MediaforceConfig, rel_path: str, *, checked: bool = False, origin: str = "queue"
) -> tuple[int, dict[str, Any], Path]:
    source = config.source_root_map[rel_path.split("/")[0]] / Path(*Path(rel_path).parts[1:])
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"original media file")
    staged = Path(config.media["staging_root"]) / rel_path
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(b"av1")
    fingerprint = file_fingerprint(source, source.stat(), 60.0)
    now = timestamp()
    with open_db(config.paths.db_path) as connection:
        item_id = int(
            connection.execute(
                library_items.insert().values(
                    source_path=str(source),
                    rel_path=rel_path,
                    media_root=Path(rel_path).parts[0],
                    parent_dir=Path(rel_path).parent.as_posix(),
                    file_name=source.name,
                    container=".mkv",
                    size_bytes=source.stat().st_size,
                    mtime_ns=source.stat().st_mtime_ns,
                    fingerprint=fingerprint,
                    duration_seconds=60.0,
                    audio_summary_json="[]",
                    subtitle_summary_json="[]",
                    last_scan_id="fixture",
                    discovered_at=now,
                    last_seen_at=now,
                    updated_at=now,
                    status="validated" if checked else "encoded",
                )
            ).inserted_primary_key[0]
        )
        item = {
            "library_item_id": item_id,
            "source_path": str(source),
            "source_fingerprint": fingerprint,
            "source_size_bytes": source.stat().st_size,
            "duration_seconds": 60.0,
            "rel_path": rel_path,
            "media_root": Path(rel_path).parts[0],
            "subtitle_summary": [],
            "resolved_policy": _approval()["policy"],
        }
        manifest_path = config.paths.project_root / f"manifest-{item_id}.json"
        manifest_path.write_text(json.dumps({"run_id": f"run-{item_id}", "items": [item]}))
        connection.execute(
            staged_artifacts.insert().values(
                library_item_id=item_id,
                manifest_run_id=f"run-{item_id}",
                manifest_path=str(manifest_path),
                item_index=0,
                encode_origin=origin,
                staging_path=str(staged),
                staging_size_bytes=staged.stat().st_size,
                staging_mtime_ns=staged.stat().st_mtime_ns,
                source_fingerprint=fingerprint,
                validation_json=json.dumps({"passed": True}) if checked else "{}",
                validated_at=now if checked else None,
                updated_at=now,
            )
        )
        connection.commit()
    return item_id, item, staged


def _probe() -> ProbeSummary:
    return ProbeSummary(
        duration_seconds=60.0,
        video_codec="av1",
        video_bitrate=100,
        width=1920,
        height=1080,
        pix_fmt="yuv420p10le",
        audio_track_count=1,
        subtitle_track_count=0,
        english_audio_count=1,
        english_subtitle_count=0,
        default_audio_language="eng",
        default_subtitle_language=None,
        audio_summary_json="[]",
        subtitle_summary_json="[]",
    )


def _no_remake(_prefix: str, _ids: Any) -> NoReturn:
    raise AssertionError("only a copy that failed a check other than its size goal is made again")


def _queue_nothing(_prefix: str, _mode: str, _ids: Any, _approval: dict[str, Any]) -> dict[str, Any]:
    raise AssertionError("A refused remake never reaches the queue.")


def _remake_refused(_prefix: str, _ids: Any) -> dict[str, Any]:
    return {"ok": False, "message": "Mediaforce is still compressing here."}


def _queueing_remake(
    config: MediaforceConfig, *, retry_failed_check: bool = True,
) -> tuple[list[list[int]], delivery.RemakeFilesFn]:
    """A remake under a current approval whose queue accepts every file, and the files it was given."""
    queued: list[list[int]] = []

    def queue_items(_prefix: str, _mode: str, ids: Any, _approval: dict[str, Any]) -> dict[str, Any]:
        queued.append(list(ids))
        return {"ok": True, "queued_library_item_ids": list(ids)}

    def remake(prefix: str, ids: Any) -> dict[str, Any]:
        return size_held.remake_staged_files(
            config, prefix, ids, now_iso=timestamp, queue_items=queue_items,
            current_approval=lambda _prefix: {"approval": "current"}, retry_failed_check=retry_failed_check,
        )

    return queued, remake


def _run(
    config: MediaforceConfig,
    approval: dict[str, Any] | None = None,
    *,
    remake_files: delivery.RemakeFilesFn = _no_remake,
) -> None:
    state = approval if approval is not None else _approval()
    with patch("mediaforce.execution.probe_media", return_value=_probe()):
        delivery.publish_checked_files_once(
            config, load_calibration_state=lambda _config, _prefix: state, remake_files=remake_files
        )


def _status(config: MediaforceConfig, item_id: int) -> str:
    with open_db(config.paths.db_path) as connection:
        return str(connection.execute(select(library_items.c.status).where(library_items.c.id == item_id)).scalar_one())


def _saved_stage(config: MediaforceConfig, item_id: int) -> dict[str, Any]:
    with open_db(config.paths.db_path) as connection:
        row = connection.execute(
            select(staged_artifacts).where(staged_artifacts.c.library_item_id == item_id)
        ).mappings().one()
        return {str(key): value for key, value in row.items()}


@pytest.mark.parametrize("evidence", ["same", "changed", "missing", "other_run"])
def test_timestamp_drift_requires_the_full_digest_from_this_encode(
        config: MediaforceConfig, evidence: str,
) -> None:
    item_id, item, staged = _stage(config, "tv/Show/Season 1/one.mkv", checked=True)
    stage = _saved_stage(config, item_id)
    picture = b"a" * (1024 * 1024)
    staged.write_bytes(picture)
    observed = observe_file(staged, full_digest=True)
    encoded_at = timestamp()
    with open_db(config.paths.db_path) as connection:
        if evidence != "missing":
            record_generated_output(
                connection, item_id, identity=observed, profile={"video_codec": "av1"},
                operation_key={"manifest_run_id": stage["manifest_run_id"] if evidence != "other_run" else "old",
                               "item_index": stage["item_index"], "encode_job_id": stage["encode_job_id"]},
                recorded_at=encoded_at,
            )
        connection.execute(staged_artifacts.update().where(staged_artifacts.c.library_item_id == item_id).values(
            encode_completed_at=encoded_at, staging_size_bytes=staged.stat().st_size,
            staging_mtime_ns=staged.stat().st_mtime_ns,
        ))
    if evidence == "changed":
        with staged.open("r+b") as stream:
            stream.seek(len(picture) // 4)
            stream.write(b"b")
        assert observe_file(staged)["sample_fingerprint"] == observed["sample_fingerprint"]
    info = staged.stat()
    os.utime(staged, ns=(info.st_atime_ns, observed["stat"][3] + 5_000_000))
    current_mtime = staged.stat().st_mtime_ns
    _run(config)
    saved = _saved_stage(config, item_id)
    if evidence == "same":
        assert _status(config, item_id) == "promoted"
        assert saved["staging_mtime_ns"] == current_mtime
        assert Path(saved["archived_source_path"]).read_bytes() == b"original media file"
        return
    assert _status(config, item_id) == "validated"
    assert not saved["promoted_at"]
    assert saved["staging_mtime_ns"] == observed["stat"][3]
    assert Path(item["source_path"]).read_bytes() == b"original media file"
    with patch.object(delivery.time, "time", return_value=10_000_000_000):
        _run(config)
    assert _saved_stage(config, item_id) == saved
    facts = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)
    assert facts is not None
    [file] = facts["files"]
    assert file["stage"] == "needs_you"
    assert file["wait_reason"] == {"code": "publish_copy_unverified"}
    with open_db(config.paths.db_path) as connection:
        for delivery_action in (delivery.validate_one_item, delivery.promote_one_item):
            with pytest.raises(ValueError):
                delivery_action(connection, config, item)
    assert _saved_stage(config, item_id) == saved
    if evidence == "changed":
        queued, remake = _queueing_remake(config, retry_failed_check=False)
        result = remake("tv/Show/Season 1", [item_id])
        assert result["queued_library_item_ids"] == [item_id]
        assert queued == [[item_id]]
        assert Path(item["source_path"]).read_bytes() == b"original media file"


def test_database_busy_backs_off_and_revives_a_legacy_publish_stop(config: MediaforceConfig) -> None:
    item_id, _, _ = _stage(config, "tv/Show/Season 1/one.mkv", checked=True)
    with open_db(config.paths.db_path) as connection:
        delivery._record_wait(connection, item_id, "failed", "Stopped.", error="OperationalError", failure_attempts=3)
    busy = OperationalError("UPDATE staged_artifacts", {}, sqlite3.OperationalError("database is locked"))
    now = 1000.0
    delay = 0.0
    with patch.object(delivery, "promote_one_item", side_effect=busy) as promote:
        for attempt in range(delivery.UNKNOWN_FAILURE_RETRY_LIMIT + 1):
            with patch.object(delivery.time, "time", return_value=now):
                _run(config)
            saved = json.loads(_saved_stage(config, item_id)["validation_json"])["automatic_publish"]
            assert saved["state"] == "waiting"
            assert "failure_attempts" not in saved
            assert saved["retry_after"] - now > delay
            delay = saved["retry_after"] - now
            now = saved["retry_after"]
            with patch.object(delivery.time, "time", return_value=now - 1):
                _run(config)
            assert promote.call_count == attempt + 1
    with patch.object(delivery.time, "time", return_value=now):
        _run(config)
    assert _status(config, item_id) == "promoted"


def test_database_lock_during_publish_recovers_the_journal_before_retrying(config: MediaforceConfig) -> None:
    item_id, item, _ = _stage(config, "tv/Show/Season 1/one.mkv", checked=True)
    busy = OperationalError("UPDATE source_moves", {}, sqlite3.OperationalError("database is locked"))
    apply = staging.apply_source_moves

    def apply_then_fail(connection: DBClient, operation: str) -> None:
        apply(connection, operation)
        raise busy

    with (
        patch.object(staging, "apply_source_moves", side_effect=apply_then_fail),
        patch.object(staging, "reconcile_source_publish", side_effect=busy),
        patch.object(delivery.time, "time", return_value=0),
    ):
        _run(config)
    held = json.loads(_saved_stage(config, item_id)["validation_json"])["automatic_publish"]
    assert held["state"] == "waiting"
    assert _status(config, item_id) == "validated"
    with storage_outage(config.source_root_map["tv"]), patch.object(delivery.time, "time", return_value=held["retry_after"]):
        _run(config)
    held = json.loads(_saved_stage(config, item_id)["validation_json"])["automatic_publish"]
    assert held["state"] == "waiting"
    assert _status(config, item_id) == "validated"
    with patch.object(delivery.time, "time", return_value=held["retry_after"]):
        _run(config)
    saved = _saved_stage(config, item_id)
    assert _status(config, item_id) == "promoted"
    assert Path(item["source_path"]).read_bytes() == b"av1"
    assert Path(saved["archived_source_path"]).read_bytes() == b"original media file"


def test_manual_movie_publish_refuses_drift_without_automatic_publishing(config: MediaforceConfig) -> None:
    item_id, item, staged = _stage(config, "movies/One/One.mkv", checked=True)
    stamp = staged.stat()
    staged.write_bytes(b"raw")
    os.utime(staged, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 5_000_000))
    with open_db(config.paths.db_path) as connection:
        with pytest.raises(staging.UnverifiedStagedCopy):
            delivery.promote_one_item(connection, config, item)
    assert _status(config, item_id) == "validated"
    assert Path(item["source_path"]).read_bytes() == b"original media file"
    assert staged.read_bytes() == b"raw"


def test_publish_retries_when_a_destination_collision_clears(config: MediaforceConfig) -> None:
    item_id, item, _ = _stage(config, "tv/Show/Season 1/one.mp4", checked=True)
    obstruction = Path(item["source_path"]).with_suffix(".mkv")
    obstruction.write_bytes(b"different file")
    with patch.object(delivery.time, "time", return_value=0):
        _run(config)
    assert obstruction.read_bytes() == b"different file"
    held = json.loads(_saved_stage(config, item_id)["validation_json"])["automatic_publish"]
    obstruction.unlink()
    with patch.object(delivery.time, "time", return_value=held["retry_after"]):
        _run(config)
    assert obstruction.read_bytes() == b"av1"
    assert _status(config, item_id) == "promoted"


@pytest.mark.parametrize("control", ["encode", "background"])
def test_pause_holds_new_checks_and_leaves_in_flight_publish_to_finish(config: MediaforceConfig, control: str) -> None:
    first, _, _ = _stage(config, "tv/Show/Season 1/first.mkv", checked=True)
    second, _, _ = _stage(config, "tv/Show/Season 1/second.mkv")
    saved_second = _saved_stage(config, second)

    def pause(is_paused: bool) -> None:
        with open_db(config.paths.db_path) as connection:
            if control == "background":
                set_background_work_paused(connection, is_paused=is_paused)
            else:
                save_queue_state(connection, {**load_queue_state(connection), "is_paused": is_paused, "updated_at": timestamp()})

    pause(True)
    with patch.object(delivery, "_try_publish_file") as attempt:
        _run(config)
    attempt.assert_not_called()
    pause(False)
    promote = delivery.promote_one_item

    def pause_during_publish(connection: DBClient, settings: MediaforceConfig, item: dict[str, Any]) -> Path:
        pause(True)
        return promote(connection, settings, item)

    with patch.object(delivery, "promote_one_item", side_effect=pause_during_publish):
        _run(config)
    assert _status(config, first) == "promoted"
    assert _saved_stage(config, second) == saved_second
    pause(False)
    _run(config)
    assert _status(config, second) == "promoted"


@pytest.mark.parametrize("control", ["encode", "background"])
def test_pause_holds_the_cadence_checks_for_waiting_files(config: MediaforceConfig, control: str) -> None:
    prefix = "tv/Show/Season 1"
    item_id, _, _ = _stage(config, f"{prefix}/one.mkv")
    actions = EngineActions(lambda: config, lambda _path: config, library_calculations=LibraryCalculations(),
                            read_kind_facts=dict, advisor_routing=default_advisor_routing())

    def pause(control_connection: DBClient, is_paused: bool) -> None:
        if control == "background":
            set_background_work_paused(control_connection, is_paused=is_paused)
        else:
            save_queue_state(control_connection, {
                **load_queue_state(control_connection), "is_paused": is_paused, "updated_at": timestamp(),
            })
        control_connection.commit()

    with open_db(config.paths.db_path) as connection:
        now = timestamp()
        connection.execute(production_holds.insert().values(
            library_item_id=item_id, prefix=prefix, mode=MODE_FOLDER, approval_identity="approved",
            reason_code="cadence_analysis_required", status=HOLD_WAITING, held_at=now, updated_at=now,
        ))
        pause(connection, True)
        before = connection.exec_driver_sql("PRAGMA data_version").scalar_one()
        actions._join_cleared_held_files()
        assert connection.exec_driver_sql("PRAGMA data_version").scalar_one() == before
        with patch("mediaforce.ops.engine_actions.open_db") as writable:
            actions._remake_waiting_samples()
        writable.assert_not_called()
        pause(connection, False)
        actions._join_cleared_held_files()
        assert connection.execute(select(library_item_evidence_state.c.library_item_id).where(
            library_item_evidence_state.c.library_item_id == item_id
        )).scalar_one() == item_id


@pytest.mark.parametrize("root", ["tv/Show/Season 1", "movies/Title", "other/Folder"])
@pytest.mark.parametrize("origin", ["queue", "cli-production"])
def test_checks_and_publishes_each_file_without_manual_action(
        config: MediaforceConfig, root: str, origin: str, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=delivery.LOGGER.name)
    item_id, item, staged = _stage(config, f"{root}/one.mkv", origin=origin)
    _run(config)
    assert _status(config, item_id) == "promoted"
    assert Path(item["source_path"]).read_bytes() == b"av1"
    assert (config.archive_root / item["rel_path"]).read_bytes() == b"original media file"
    assert not staged.exists()
    _run(config)
    assert (config.archive_root / item["rel_path"]).read_bytes() == b"original media file"
    [event] = [record for record in caplog.records if record.name == delivery.LOGGER.name]
    assert event.levelno == logging.INFO
    assert item["rel_path"] in event.getMessage()


def test_ready_file_publishes_beside_running_and_failed_siblings(config: MediaforceConfig) -> None:
    good_id, good, _ = _stage(config, "tv/Show/Season 1/good.mkv")
    failed_id, _, failed_stage = _stage(config, "tv/Show/Season 1/failed.mkv")
    busy_id, busy, _ = _stage(config, "tv/Show/Season 1/busy.mkv")
    with open_db(config.paths.db_path) as connection:
        failed_stage.write_bytes(b"drifted")
        for job_id, kind, item in [("parent", "folder", good), ("child", "shard", busy)]:
            manifest_path = config.paths.project_root / f"active-{job_id}.json"
            manifest_path.write_text(json.dumps({"items": [item]}))
            connection.execute(
                encode_jobs.insert().values(
                    job_id=job_id,
                    job_kind=kind,
                    status="running",
                    prefix="tv/Show/Season 1",
                    manifest_path=str(manifest_path),
                    manifest_indexes_json="[0]",
                    host_json="{}",
                    item_count=1,
                    created_at=timestamp(),
                    updated_at=timestamp(),
                )
            )
        connection.commit()
    _run(config)
    assert _status(config, good_id) == "promoted"
    assert _status(config, failed_id) == "encoded"
    assert _status(config, busy_id) == "encoded"


@pytest.mark.parametrize(
    "problem",
    [
        "approval_changed",
        "approval_revoked",
        "original_changed",
        "validation_failed",
        "calibration",
        "invalid_contract",
        "unknown_origin",
    ],
)
def test_unapproved_or_failed_files_are_not_published(config: MediaforceConfig, problem: str) -> None:
    item_id, item, _ = _stage(
        config, "tv/Show/Season 1/one.mkv", origin="calibration" if problem == "calibration" else "queue"
    )
    approval = _approval()
    if problem == "approval_changed":
        approval["policy"] = {"video": {"preset": 5}}
        approval["accepted_policy_hash"] = calibration_policy_hash(approval)
    if problem == "approval_revoked":
        approval.pop("accepted_at")
    if problem == "original_changed":
        Path(item["source_path"]).write_bytes(b"new original")
    if problem == "invalid_contract":
        path = config.paths.project_root / f"manifest-{item_id}.json"
        manifest = json.loads(path.read_text())
        manifest["selection"] = {"production_approval_contract": {"policy_hash": approval["accepted_policy_hash"]}}
        path.write_text(json.dumps(manifest))
    with open_db(config.paths.db_path) as connection:
        if problem == "validation_failed":
            connection.execute(
                staged_artifacts.update()
                .where(staged_artifacts.c.library_item_id == item_id)
                .values(validation_json='{"passed":false}')
            )
        if problem == "unknown_origin":
            connection.execute(
                staged_artifacts.update()
                .where(staged_artifacts.c.library_item_id == item_id)
                .values(encode_origin=None)
            )
        connection.commit()
    _run(config, approval, remake_files=_remake_refused)
    assert _status(config, item_id) == "encoded"
    assert not (config.archive_root / item["rel_path"]).exists()


def test_temporary_publish_failure_retries_without_holding_siblings(config: MediaforceConfig) -> None:
    waiting_id, _, _ = _stage(config, "tv/Show/Season 1/waiting.mkv", checked=True)
    ready_id, _, _ = _stage(config, "tv/Show/Season 1/ready.mkv", checked=True)
    promote = delivery.promote_one_item

    def sometimes_wait(publish_connection: DBClient, publish_config: MediaforceConfig, item: dict[str, Any]) -> Path:
        if item["library_item_id"] == waiting_id:
            raise PromotionWaiting("Waiting for enough free space.")
        return promote(publish_connection, publish_config, item)

    with patch.object(delivery, "promote_one_item", side_effect=sometimes_wait):
        _run(config)
        _run(config)
    assert _status(config, waiting_id) == "validated"
    assert _status(config, ready_id) == "promoted"
    with open_db(config.paths.db_path) as connection:
        report = staged_integrity_report(connection, config, "tv/Show/Season 1", discover=False)
        assert "Waiting for enough free space" in next(r.detail for r in report.records if r.item_id == waiting_id)
        events = connection.execute(
            select(item_events).where(
                item_events.c.library_item_id == waiting_id, item_events.c.event_type == "automatic_publish_waiting"
            )
        ).all()
        assert len(events) == 1
    with patch.object(delivery.time, "time", return_value=delivery.time.time() + delivery.PUBLISH_RETRY_DELAY_SECONDS + 1):
        _run(config)
    assert _status(config, waiting_id) == "promoted"


def test_validation_failure_keeps_original_and_other_file_publishes(config: MediaforceConfig) -> None:
    failed_id, _, _ = _stage(config, "tv/Show/Season 1/failed.mkv")
    ready_id, _, _ = _stage(config, "tv/Show/Season 1/ready.mkv")
    validate = delivery.validate_one_item

    def failed_check(connection: DBClient, config: MediaforceConfig, item: dict[str, Any]) -> dict[str, Any]:
        if item["library_item_id"] == failed_id:
            with patch("mediaforce.execution.probe_media", return_value=replace(_probe(), video_codec="h264")):
                return validate(connection, config, item)
        return validate(connection, config, item)

    with patch.object(delivery, "validate_one_item", side_effect=failed_check):
        _run(config, remake_files=_remake_refused)
    assert _status(config, failed_id) == "encoded"
    assert _status(config, ready_id) == "promoted"


def test_retains_preexisting_rollback_copy(config: MediaforceConfig) -> None:
    _, item, _ = _stage(config, "tv/Show/Season 1/one.mkv")
    archive = config.archive_root / item["rel_path"]
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_bytes(b"earlier rollback")
    _run(config)
    assert archive.read_bytes() == b"original media file"
    assert any(path.read_bytes() == b"earlier rollback" for path in archive.parent.iterdir() if path != archive)


def test_unsafe_restore_is_recorded_and_not_retried(config: MediaforceConfig) -> None:
    item_id, _, _ = _stage(config, "tv/Show/Season 1/one.mkv", checked=True)
    with patch.object(delivery, "promote_one_item", side_effect=PromotionRestoreError("restore failed")) as promote:
        _run(config)
        _run(config)
    assert promote.call_count == 1
    with open_db(config.paths.db_path) as connection:
        report = staged_integrity_report(connection, config, "tv/Show/Season 1", discover=False)
        assert "could not put the files back" in report.records[0].detail
    assert _status(config, item_id) == "validated"


def test_worker_skips_locked_file_and_publishes_another(config: MediaforceConfig) -> None:
    item_id, _, _ = _stage(config, "tv/Show/Season 1/locked.mkv")
    ready_id, _, _ = _stage(config, "tv/Show/Season 1/ready.mkv")
    started, release = threading.Event(), threading.Event()

    def hold() -> None:
        with delivery_lock(config.paths.db_path, item_id):
            started.set()
            release.wait(5)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert started.wait(5)
        _run(config)
        assert _status(config, item_id) == "encoded"
        assert _status(config, ready_id) == "promoted"
    finally:
        release.set()
        thread.join()


def test_unreadable_check_record_does_not_stop_other_files(config: MediaforceConfig) -> None:
    failed_id, _, _ = _stage(config, "tv/Show/Season 1/broken.mkv")
    ready_id, _, _ = _stage(config, "tv/Show/Season 1/ready.mkv")
    with open_db(config.paths.db_path) as connection:
        connection.execute(
            staged_artifacts.update()
            .where(staged_artifacts.c.library_item_id == failed_id)
            .values(validation_json="broken-json")
        )
        connection.commit()
    _run(config)
    assert _status(config, ready_id) == "promoted"
    assert _status(config, failed_id) == "encoded"
    with open_db(config.paths.db_path) as connection:
        row = connection.execute(
            select(staged_artifacts.c.validation_json).where(staged_artifacts.c.library_item_id == failed_id)
        ).scalar_one()
        assert json.loads(row)["unreadable_validation_json"] == "broken-json"


def test_manual_delivery_after_automatic_delivery_preserves_original(config: MediaforceConfig) -> None:
    _, item, _ = _stage(config, "tv/Show/Season 1/one.mkv")
    _run(config)
    with open_db(config.paths.db_path) as connection:
        path = delivery.promote_one_item(connection, config, item)
        checked = delivery.validate_one_item(connection, config, item)
    assert checked["passed"]
    assert path.read_bytes() == b"av1"
    assert (config.archive_root / item["rel_path"]).read_bytes() == b"original media file"


def test_approval_revoked_during_validation_prevents_publishing(config: MediaforceConfig) -> None:
    item_id, item, _ = _stage(config, "tv/Show/Season 1/one.mkv")
    approval = _approval()
    validate = delivery.validate_one_item

    def revoke(connection: DBClient, config: MediaforceConfig, item: dict[str, Any]) -> dict[str, Any]:
        result = validate(connection, config, item)
        approval.pop("accepted_at")
        return result

    with patch.object(delivery, "validate_one_item", side_effect=revoke):
        _run(config, approval)
    assert _status(config, item_id) == "validated"
    assert Path(item["source_path"]).read_bytes() == b"original media file"
    assert not (config.archive_root / item["rel_path"]).exists()


def test_app_supervises_automatic_delivery_with_its_leadership(config: MediaforceConfig) -> None:
    sweep = Mock()
    with (
        patch.object(engine_runtime, "_acquire_background_worker_leadership", return_value=Mock()),
        patch.object(engine_runtime, "_start_calibration_queue_worker"),
        patch.object(engine_runtime, "_start_encode_queue_worker"),
        patch.object(engine_runtime, "_start_controller_storage_worker"),
        patch.object(engine_runtime, "_start_host_recovery_worker"),
        patch.object(engine_runtime, "_start_catalog_refresh_worker"),
        patch.object(engine_runtime, "_start_supervised_worker") as start,
    ):
        runtime = engine_runtime.start_background_workers(config, automatic_publish_sweep=sweep)
    assert runtime is not None
    start.call_args.kwargs["process_once_fn"]()
    assert sweep.call_args.args == (start.call_args.kwargs["stop_event"],)


@pytest.mark.parametrize("problem", ["failed_check", "drifted", "missing"])
def test_repeated_integrity_hold_keeps_one_bounded_reason(
    config: MediaforceConfig, problem: str
) -> None:
    item_id, _, staged = _stage(config, "tv/Show/Season 1/held.mkv")
    if problem == "drifted":
        staged.write_bytes(b"changed output")
    elif problem == "missing":
        staged.unlink()
    else:
        with open_db(config.paths.db_path) as connection:
            connection.execute(
                staged_artifacts.update()
                .where(staged_artifacts.c.library_item_id == item_id)
                .values(validation_json='{"passed":false}')
            )
            connection.commit()
    for attempt in range(5):
        with patch.object(delivery.time, "time", return_value=attempt * (delivery.PUBLISH_RETRY_DELAY_SECONDS + 1)):
            _run(config, remake_files=_remake_refused)
    with open_db(config.paths.db_path) as connection:
        events = (
            connection.execute(
                select(item_events.c.details_json).where(
                    item_events.c.library_item_id == item_id,
                    item_events.c.event_type == "automatic_publish_waiting",
                ).order_by(item_events.c.id)
            )
            .scalars()
            .all()
        )
        # A refused remake records each try until it reaches the owner, then stops.
        assert len(events) == (delivery.UNKNOWN_FAILURE_RETRY_LIMIT if problem == "failed_check" else 1)
        reason = json.loads(events[-1])["reason"]
        report = staged_integrity_report(
            connection, config, "tv/Show/Season 1", discover=False
        )
        assert report.records[0].detail.count(reason) == 1


@pytest.mark.parametrize("intermittent_storage_wait", [False, True])
def test_unknown_failure_retries_then_holds_without_stopping_siblings(
    config: MediaforceConfig, intermittent_storage_wait: bool,
) -> None:
    failed_id, failed_item, _ = _stage(
        config, "tv/Show/Season 1/failed.mkv", checked=True
    )
    ready_id, _, _ = _stage(config, "tv/Show/Season 1/ready.mkv", checked=True)
    promote = delivery.promote_one_item
    failed_calls = 0

    def fail(
        connection: DBClient,
        config: MediaforceConfig,
        item: dict[str, Any],
    ) -> Path:
        nonlocal failed_calls
        if item["library_item_id"] == failed_id:
            failed_calls += 1
            if intermittent_storage_wait and failed_calls % 2 == 0:
                raise ConnectionError("storage unavailable")
            raise RuntimeError("unclassified failure")
        return promote(connection, config, item)

    with patch.object(delivery, "promote_one_item", side_effect=fail) as attempts:
        for _ in range(delivery.UNKNOWN_FAILURE_RETRY_LIMIT * 2 + 2):
            with patch.object(delivery.time, "time", return_value=_ * (delivery.PUBLISH_RETRY_DELAY_SECONDS * delivery.UNKNOWN_FAILURE_RETRY_LIMIT + 1)):
                _run(config)
    expected_failures = delivery.UNKNOWN_FAILURE_RETRY_LIMIT * 2 - 1 if intermittent_storage_wait else delivery.UNKNOWN_FAILURE_RETRY_LIMIT
    assert attempts.call_count == expected_failures + 1
    assert _status(config, ready_id) == "promoted"
    with open_db(config.paths.db_path) as connection:
        saved = json.loads(
            connection.execute(
                select(staged_artifacts.c.validation_json).where(
                    staged_artifacts.c.library_item_id == failed_id
                )
            ).scalar_one()
        )
        assert saved["automatic_publish"]["state"] == "failed"
    # A deliberate new check clears the terminal hold and supports a manual retry.
    with (
        open_db(config.paths.db_path) as connection,
        patch("mediaforce.execution.probe_media", return_value=_probe()),
    ):
        delivery.validate_one_item(connection, config, failed_item)
    _run(config)
    assert _status(config, failed_id) == "promoted"


def test_shutdown_stops_between_files(config: MediaforceConfig) -> None:
    first, _, _ = _stage(config, "tv/Show/Season 1/one.mkv", checked=True)
    second, _, _ = _stage(config, "tv/Show/Season 1/two.mkv", checked=True)
    stop = threading.Event()
    promote = delivery.promote_one_item

    def finish_one(
        connection: DBClient,
        config: MediaforceConfig,
        item: dict[str, Any],
    ) -> Path:
        result = promote(connection, config, item)
        stop.set()
        return result

    with (
        patch.object(delivery, "promote_one_item", side_effect=finish_one),
        patch("mediaforce.execution.probe_media", return_value=_probe()),
    ):
        delivery.publish_checked_files_once(
            config, load_calibration_state=lambda *_args: _approval(), remake_files=_no_remake, stop_event=stop
        )
    assert _status(config, first) == "promoted"
    assert _status(config, second) == "validated"


@pytest.mark.parametrize("origin", ["cli-review", "cli"])
def test_stored_cli_review_and_legacy_cli_output_do_not_auto_publish(
    config: MediaforceConfig, origin: str
) -> None:
    item_id, item, _ = _stage(config, "tv/Show/Season 1/review.mkv", checked=True)
    with open_db(config.paths.db_path) as connection:
        connection.execute(
            staged_artifacts.update()
            .where(staged_artifacts.c.library_item_id == item_id)
            .values(encode_origin=origin)
        )
        connection.commit()
    _run(config)
    assert _status(config, item_id) == "validated"
    assert Path(item["source_path"]).read_bytes() == b"original media file"


def test_unapproved_draft_does_not_hide_accepted_parent(
    config: MediaforceConfig,
) -> None:
    item_id, _, _ = _stage(config, "tv/Show/Season 1/one.mkv")

    def load(_config: MediaforceConfig, prefix: str) -> dict[str, Any] | None:
        return _approval() if prefix == "tv/Show" else {"policy": {}, "mode": "sample"}

    with patch("mediaforce.execution.probe_media", return_value=_probe()):
        delivery.publish_checked_files_once(config, load_calibration_state=load, remake_files=_no_remake)
    assert _status(config, item_id) == "promoted"


@pytest.mark.parametrize("season_approval", ["none", "own_sample", "too_old"])
def test_a_show_run_file_publishes_only_while_the_show_approval_governs_it(
    config: MediaforceConfig, season_approval: str
) -> None:
    item_id, item, _ = _stage(config, "tv/Show/Season 1/one.mkv")
    show = {**_approval(), "sample_item": {"resolved_operator_intent": {"request": {"compression_intent": "balanced"}}}}
    manifest_path = config.paths.project_root / f"manifest-{item_id}.json"
    manifest_path.write_text(json.dumps({
        "run_id": f"run-{item_id}",
        "items": [item],
        "selection": {"production_approval_contract": production_approval_contract(show)},
    }))
    season = {**show, "job_id": "season-sample", "accepted_sample_job_id": "season-sample"}
    if season_approval == "too_old":
        season.pop("accepted_policy_hash")
    approvals = {"tv/Show": show, **({"tv/Show/Season 1": season} if season_approval != "none" else {})}

    with patch("mediaforce.execution.probe_media", return_value=_probe()):
        delivery.publish_checked_files_once(
            config, load_calibration_state=lambda _config, prefix: approvals.get(prefix), remake_files=_no_remake
        )

    # The season's own approval governs its files even when it is too old to check against.
    assert (_status(config, item_id) == "promoted") == (season_approval == "none")


def test_publish_keeps_files_in_place_when_it_cannot_check_for_a_previous_backup(config: MediaforceConfig) -> None:
    item_id, item, staged = _stage(config, "tv/Show/Season 1/one.mkv", checked=True)
    archive = config.archive_root / item["rel_path"]
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"earlier rollback")
    with storage_outage(archive):
        _run(config)
    assert archive.read_bytes() == b"earlier rollback"
    assert staged.is_file()
    assert _status(config, item_id) == "validated"
    assert Path(item["source_path"]).read_bytes() == b"original media file"


def test_retained_rollback_is_counted_and_owner_cleanup_reaches_it(
    config: MediaforceConfig,
) -> None:
    _, item, _ = _stage(config, "tv/Show/Season 1/one.mkv")
    archive = config.archive_root / item["rel_path"]
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_bytes(b"earlier rollback")
    _run(config)
    with open_db(config.paths.db_path) as connection:
        folders = list_completed_folders(
            connection,
            archive_root=config.archive_root,
            folder_group=engine_runtime.folder_group,
        )
    assert folders[0].archived_backup_count == 2
    assert folders[0].archived_backup_size_bytes == len(b"earlier rollback") + len(
        b"original media file"
    )
    result = clear_archive_cleanup_action(config)
    assert result["removed_count"] == folders[0].archived_backup_count
    assert not any(path.is_file() for path in config.archive_root.rglob("*"))
    assert Path(item["source_path"]).read_bytes() == b"av1"


@pytest.mark.parametrize("reachable_folder", [False, True])
def test_short_storage_outage_does_not_exhaust_retries(config: MediaforceConfig, reachable_folder: bool) -> None:
    item_id, item, _ = _stage(config, "tv/Show/Season 1/one.mkv", checked=True)
    source = Path(item["source_path"])
    with ExitStack() as stack:
        if reachable_folder:
            parked = source.with_suffix(".unavailable")
            source.rename(parked)
            stack.callback(parked.rename, source)
        else:
            stack.enter_context(storage_outage(source))
        for now in (0, 2, 4):
            with patch.object(delivery.time, "time", return_value=now):
                _run(config)
    with patch.object(delivery.time, "time", return_value=6):
        _run(config)
    assert _status(config, item_id) == "validated"
    with patch.object(delivery.time, "time", return_value=delivery.PUBLISH_RETRY_DELAY_SECONDS + 1):
        _run(config)
    assert _status(config, item_id) == "promoted"


def test_storage_read_timeout_waits_without_using_up_tries(config: MediaforceConfig) -> None:
    item_id, _, _ = _stage(config, "tv/Show/Season 1/one.mkv")
    stalled_read = subprocess.TimeoutExpired(["ffprobe"], 60)
    for attempt in range(delivery.UNKNOWN_FAILURE_RETRY_LIMIT + 1):
        with (
            patch.object(delivery, "validate_one_item", side_effect=stalled_read),
            patch.object(delivery.time, "time", return_value=attempt * (delivery.PUBLISH_RETRY_DELAY_SECONDS + 1)),
        ):
            _run(config)
    with open_db(config.paths.db_path) as connection:
        saved = json.loads(connection.execute(
            select(staged_artifacts.c.validation_json).where(staged_artifacts.c.library_item_id == item_id)
        ).scalar_one())["automatic_publish"]
    assert saved["state"] == "waiting"
    assert "timed out" in saved["reason"]
    assert "failure_attempts" not in saved
    with patch.object(delivery.time, "time", return_value=10_000):
        _run(config)
    assert _status(config, item_id) == "promoted"


def test_pause_without_a_named_error_is_checked_once_more(config: MediaforceConfig) -> None:
    pause = {"state": "failed", "reason": "Automatic publishing paused after retrying.", "failure_attempts": 3}
    unnamed_id, _, _ = _stage(config, "tv/Show/Season 1/unnamed.mkv")
    named_id, _, _ = _stage(config, "tv/Show/Season 1/named.mkv")
    with open_db(config.paths.db_path) as connection:
        for item_id, record in ((unnamed_id, pause), (named_id, {**pause, "error": "RuntimeError"})):
            connection.execute(
                staged_artifacts.update()
                .where(staged_artifacts.c.library_item_id == item_id)
                .values(validation_json=json.dumps({"passed": True, "automatic_publish": record}))
            )
        connection.commit()
    validate = delivery.validate_one_item
    with patch.object(delivery, "validate_one_item", side_effect=validate) as checks:
        _run(config)
    assert [call.args[2]["library_item_id"] for call in checks.call_args_list] == [unnamed_id]
    assert _status(config, unnamed_id) == "promoted"
    assert _status(config, named_id) == "encoded"


def test_changing_free_space_counts_do_not_create_wait_events(config: MediaforceConfig) -> None:
    item_id, _, _ = _stage(config, "tv/Show/Season 1/one.mkv", checked=True)
    with patch.object(delivery, "promote_one_item", side_effect=[
        PromotionWaiting("Need 100 bytes but only 4 is available", reason_code="space_reserve"),
        PromotionWaiting("Need 100 bytes but only 3 is available", reason_code="space_reserve"),
        PromotionWaiting("Need 100 bytes but only 2 is available", reason_code="space_reserve"),
    ]):
        for attempt in range(3):
            with patch.object(delivery.time, "time", return_value=attempt * (delivery.PUBLISH_RETRY_DELAY_SECONDS + 1)):
                _run(config)
    with open_db(config.paths.db_path) as connection:
        events = connection.execute(select(item_events.c.details_json).where(
            item_events.c.library_item_id == item_id,
            item_events.c.event_type == "automatic_publish_waiting",
        )).scalars().all()
    assert len(events) == 1


def test_reports_changed_approval_and_source_together(config: MediaforceConfig) -> None:
    item_id, item, _ = _stage(config, "tv/Show/Season 1/one.mkv")
    approval = _approval()
    approval.pop("accepted_at")
    Path(item["source_path"]).write_bytes(b"replaced original")
    _run(config, approval)
    with open_db(config.paths.db_path) as connection:
        saved = json.loads(connection.execute(select(staged_artifacts.c.validation_json).where(
            staged_artifacts.c.library_item_id == item_id)).scalar_one())
    reason = saved["automatic_publish"]["reason"]
    assert "matching sample approval" in reason
    assert "original changed" in reason


def test_retained_rollback_count_survives_best_effort_history_failure(config: MediaforceConfig) -> None:
    from mediaforce import execution
    _, item, _ = _stage(config, "tv/Show/Season 1/one.mkv")
    archive = config.archive_root / item["rel_path"]
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_bytes(b"earlier rollback")
    record = execution._record_event
    def fail_history(connection: DBClient, item_id: int, event_type: str, details: dict[str, Any]) -> None:
        if event_type == "promotion_completed":
            raise RuntimeError("history write unavailable")
        record(connection, item_id, event_type, details)
    with patch.object(execution, "_record_event", side_effect=fail_history):
        _run(config)
    with open_db(config.paths.db_path) as connection:
        folders = list_completed_folders(connection, archive_root=config.archive_root, folder_group=engine_runtime.folder_group)
    assert folders[0].archived_backup_count == 2
    assert Path(item["source_path"]).read_bytes() == b"av1"


def test_manual_publish_waiting_for_encode_rechecks_validation(config: MediaforceConfig) -> None:
    item_id, item, staged = _stage(config, "tv/Show/Season 1/one.mkv", checked=True)
    started = threading.Event()
    failures: list[Exception] = []
    def publish() -> None:
        with open_db(config.paths.db_path) as connection:
            started.set()
            try:
                delivery.promote_one_item(connection, config, item)
            except Exception as exc:
                failures.append(exc)
    with delivery_lock(config.paths.db_path, item_id):
        thread = threading.Thread(target=publish)
        thread.start()
        assert started.wait(5)
        staged.write_bytes(b"unchecked replacement")
        with open_db(config.paths.db_path) as connection:
            connection.execute(staged_artifacts.update().where(staged_artifacts.c.library_item_id == item_id)
                               .values(validation_json='{"passed":true}', validated_at=None))
            connection.commit()
    thread.join(5)
    assert not thread.is_alive()
    assert len(failures) == 1
    assert "must be validated" in str(failures[0])
    assert Path(item["source_path"]).read_bytes() == b"original media file"
    assert staged.read_bytes() == b"unchecked replacement"


@pytest.mark.parametrize("rel_path", ["movies/Title.avi", "tv/Show/Episode 01.avi"])
def test_loose_file_rollback_counts_and_cleanup_follow_owner(config: MediaforceConfig, rel_path: str) -> None:
    _, item, _ = _stage(config, rel_path)
    archive = config.archive_root / item["rel_path"]
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_bytes(b"earlier rollback")
    _run(config)
    with open_db(config.paths.db_path) as connection:
        folders = list_completed_folders(connection, archive_root=config.archive_root, folder_group=engine_runtime.folder_group)
    assert folders[0].archived_backup_count == 2
    result = clear_archive_cleanup_action(config)
    assert result["removed_count"] == 2
    assert not any(path.is_file() for path in config.archive_root.rglob("*"))
    assert Path(item["source_path"]).with_suffix(".mkv").read_bytes() == b"av1"


def test_collision_holds_both_files_for_a_manual_choice(config: MediaforceConfig) -> None:
    first, first_item, _ = _stage(config, "tv/Show/Season 1/one.mp4", checked=True)
    second, second_item, _ = _stage(config, "tv/Show/Season 1/one.avi", checked=True)
    _run(config)
    assert _status(config, first) == "validated"
    assert _status(config, second) == "validated"
    assert not Path(first_item["source_path"]).with_suffix(".mkv").exists()
    assert Path(second_item["source_path"]).read_bytes() == b"original media file"


def test_publish_waits_when_it_cannot_check_the_missing_sources_folder(config: MediaforceConfig) -> None:
    item_id, item, staged = _stage(config, "tv/Show/Season 1/one.mkv", checked=True)
    source = Path(item["source_path"])
    source.unlink()
    with storage_outage(source.parent):
        _run(config)
    with open_db(config.paths.db_path) as connection:
        record = staged_integrity_report(connection, config, item["rel_path"], discover=False).records[0]
    assert record.item_id == item_id
    assert "retry" in (record.publish_wait_reason or "").lower()
    assert staged.is_file()


def test_missing_source_has_a_specific_wait_when_parent_is_reachable(config: MediaforceConfig) -> None:
    item_id, item, _ = _stage(config, "tv/Show/Season 1/one.mkv", checked=True)
    Path(item["source_path"]).unlink()
    _run(config)
    with open_db(config.paths.db_path) as connection:
        saved = json.loads(connection.execute(select(staged_artifacts.c.validation_json).where(
            staged_artifacts.c.library_item_id == item_id)).scalar_one())
    assert "missing from a reachable folder" in saved["automatic_publish"]["reason"]
    assert "retry this file" not in saved["automatic_publish"]["reason"]


def test_malformed_sibling_job_does_not_hold_a_finished_file(config: MediaforceConfig) -> None:
    ready_id, _, _ = _stage(config, "tv/Show/Season 1/ready.mkv")
    manifest = config.paths.project_root / "malformed-job.json"
    manifest.write_text('{"items":[]}')
    with open_db(config.paths.db_path) as connection:
        connection.execute(encode_jobs.insert().values(job_id="broken", job_kind="shard", status="running",
            prefix="tv/Show/Season 1", manifest_path=str(manifest), manifest_indexes_json="[0]", host_json="{}",
            item_count=1, created_at=timestamp(), updated_at=timestamp()))
        connection.commit()
    _run(config)
    assert _status(config, ready_id) == "promoted"


def test_storage_loss_after_validation_keeps_its_reason_and_waits_to_publish(config: MediaforceConfig) -> None:
    item_id, item, staged = _stage(config, "tv/Show/Season 1/check.mkv")
    validate = delivery.validate_one_item
    with ExitStack() as stack:
        def validate_then_lose_storage(*args: Any, **kwargs: Any) -> dict[str, Any]:
            result = validate(*args, **kwargs)
            stack.enter_context(storage_outage(staged))
            return result

        stack.enter_context(patch.object(delivery, "validate_one_item", validate_then_lose_storage))
        _run(config)
    with open_db(config.paths.db_path) as connection:
        record = staged_integrity_report(connection, config, item["rel_path"], discover=False).records[0]
    assert "storage" in (record.publish_wait_reason or "").lower()
    assert _status(config, item_id) == "validated"
    assert staged.is_file()


def test_wait_reason_is_public_without_duplicate_details(config: MediaforceConfig) -> None:
    _, _, staged = _stage(config, "tv/Show/Season 1/one.mkv")
    staged.unlink()
    _run(config)
    with open_db(config.paths.db_path) as connection:
        record = staged_integrity_report(connection, config, "tv/Show/Season 1", discover=False).records[0]
    assert record.publish_wait_reason is not None
    assert record.to_payload()["publish_wait_reason"] == record.publish_wait_reason
    assert record.detail.count(record.publish_wait_reason) == 1


def test_owner_cleanup_preserves_an_original_during_publication(config: MediaforceConfig) -> None:
    from mediaforce import execution
    _stage(config, "tv/Show/Season 1/done.mkv", checked=True)
    _run(config)
    _, item, _ = _stage(config, "tv/Show/Season 1/publishing.mkv", checked=True)
    moved, release = threading.Event(), threading.Event()
    failures: list[Exception] = []
    def probe(_path: Path) -> ProbeSummary:
        moved.set()
        assert release.wait(5)
        raise RuntimeError("final probe failed")
    def publish() -> None:
        with open_db(config.paths.db_path) as connection:
            try:
                execution.promote_one_item(connection, config, item)
            except Exception as exc:
                failures.append(exc)
    with patch.object(execution, "probe_media", side_effect=probe):
        thread = threading.Thread(target=publish)
        thread.start()
        try:
            assert moved.wait(5)
            result = clear_archive_cleanup_action(config)
            assert result["ok"] is False
            assert result["removed_count"] == 0
        finally:
            release.set()
            thread.join(5)
    assert not thread.is_alive()
    assert len(failures) == 1
    assert not isinstance(failures[0], PromotionRestoreError)
    assert Path(item["source_path"]).read_bytes() == b"original media file"
    result = clear_archive_cleanup_action(config)
    assert result["ok"] is True
    assert result["removed_count"] == 1


def test_cleanup_keeps_originals_needed_by_an_unpublished_sibling(config: MediaforceConfig) -> None:
    _stage(config, "tv/Show/Season 1/done.mkv", checked=True)
    _run(config)
    item_id, item, _ = _stage(config, "tv/Show/Season 1/unsafe.mkv", checked=True)
    original = Path(item["source_path"])
    archived = config.archive_root / item["rel_path"]
    archived.parent.mkdir(parents=True, exist_ok=True)
    original.rename(archived)
    retained = archived.with_name(f".{archived.name}.promotion-backup-fixture")
    retained.write_bytes(b"previous original")
    with open_db(config.paths.db_path) as connection:
        delivery._record_wait(connection, item_id, "unsafe", "Inspect and restore this file.")
    result = clear_archive_cleanup_action(config)
    assert result["removed_count"] == 1
    assert result["preserved_count"] == 2
    assert "Inspect and restore" in result["message"]
    assert archived.read_bytes() == b"original media file"
    assert retained.read_bytes() == b"previous original"
    assert not (config.archive_root / "tv/Show/Season 1/done.mkv").exists()
    archived.rename(original)
    _run(config)
    assert _status(config, item_id) != "promoted"


def _encoder_size_record(
    config: MediaforceConfig, rel_path: str, *, lower: int, upper: int, band_in_plan: bool = True
) -> tuple[int, dict[str, Any]]:
    """Stage a file the way the encoder leaves it after its final size check against that band."""
    item_id, item, staged = _stage(config, rel_path)
    staged_bytes = staged.stat().st_size
    status = "over_target" if staged_bytes > upper else "under_target" if staged_bytes < lower else "inside_target_band"
    if band_in_plan:
        item["resolved_operator_intent"] = {
            "size_goal": {"final_lower_bound_bytes": lower, "final_upper_bound_bytes": upper, "target_size_bytes": lower}
        }
    manifest_path = config.paths.project_root / f"manifest-{item_id}.json"
    manifest_path.write_text(json.dumps({"run_id": f"run-{item_id}", "items": [item]}))
    passed = status == "inside_target_band"
    encoder_record = {
        "passed": passed,
        "target_size_verification": {
            "status": status, "passed": passed, "lower_bound_bytes": lower, "upper_bound_bytes": upper,
            "actual_output_bytes": staged_bytes, "retry_allowed": False,
            "retry_reason": None if passed else "The final-size retry budget is used up.",
        },
        "target_size_trace": None,
    }
    with open_db(config.paths.db_path) as connection:
        connection.execute(
            staged_artifacts.update()
            .where(staged_artifacts.c.library_item_id == item_id)
            .values(validation_json=json.dumps(encoder_record))
        )
        connection.commit()
    return item_id, item


def _keep(config: MediaforceConfig, item_id: int, item: dict[str, Any]) -> dict[str, Any]:
    def validate_items(_prefix: str, _ids: Any) -> dict[str, Any]:
        with patch("mediaforce.execution.probe_media", return_value=_probe()), open_db(config.paths.db_path) as connection:
            result = delivery.validate_one_item(connection, config, item)
        return {"ok": True, "validated_count": int(bool(result["passed"]))}

    return size_held.decide_size_held_file(
        config, "tv/Show/Season 1", item_id, keep=True, now_iso=timestamp,
        validate_items=validate_items, queue_items=lambda *_args: pytest.fail("keeping must not queue anything"),
    )


def _remake_reason(config: MediaforceConfig, item_id: int) -> str | None:
    with open_db(config.paths.db_path) as connection:
        details = size_held.staged_remake_details(
            connection, _load_remake_row(connection, item_id), "tv/Show/Season 1",
            current_approval=lambda _prefix: None,
        )
    return details["reason"] if details is not None else None


@pytest.mark.parametrize("band_in_plan", [True, False], ids=["band_in_plan", "no_band_in_plan"])
def test_encoder_copy_only_under_its_size_goal_is_checked_then_asks_keep_or_make_again(
    config: MediaforceConfig, band_in_plan: bool
) -> None:
    item_id, item = _encoder_size_record(
        config, "tv/Show/Season 1/too-small.mkv", lower=10, upper=20, band_in_plan=band_in_plan
    )

    _run(config)

    assert _status(config, item_id) == "encoded"
    assert not (config.archive_root / item["rel_path"]).exists()
    with open_db(config.paths.db_path) as connection:
        saved = json.loads(str(connection.execute(
            select(staged_artifacts.c.validation_json).where(staged_artifacts.c.library_item_id == item_id)
        ).scalar_one()))
    assert [check["message"] for check in saved["checks"] if not check["passed"]] == [FINAL_SIZE_GOAL_CHECK]
    facts = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)
    assert facts is not None
    assert facts["files"][0]["wait_reason"] == {"code": "check_failed"}
    assert _remake_reason(config, item_id) == "final_size"

    result = _keep(config, item_id, item)
    assert result["ok"], result
    _run(config)
    assert _status(config, item_id) == "promoted"


@pytest.mark.parametrize("band_in_plan", [True, False], ids=["band_in_plan", "no_band_in_plan"])
def test_copy_only_over_its_size_keeps_the_original_without_asking(
    config: MediaforceConfig, band_in_plan: bool
) -> None:
    item_id, item = _encoder_size_record(
        config, "tv/Show/Season 1/too-big.mkv", lower=1, upper=2, band_in_plan=band_in_plan
    )
    staged = Path(config.media["staging_root"]) / item["rel_path"]

    _run(config)

    assert _kept_reason(config, item_id) == size_held.OVER_SIZE_KEEP_REASON
    assert not staged.exists()
    assert Path(item["source_path"]).read_bytes() == b"original media file"
    payload = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)
    assert payload is not None
    [episode] = payload["files"]
    assert episode["stage"] == "kept_original"


def test_encoder_size_miss_with_another_failure_stays_failed(config: MediaforceConfig) -> None:
    item_id, item = _encoder_size_record(config, "tv/Show/Season 1/broken.mkv", lower=1, upper=2)

    with patch("mediaforce.execution.probe_media", return_value=replace(_probe(), video_codec="h264")):
        delivery.publish_checked_files_once(
            config, load_calibration_state=lambda _config, _prefix: _approval(), remake_files=_remake_refused
        )

    with open_db(config.paths.db_path) as connection:
        report = staged_integrity_report(connection, config, "tv/Show/Season 1", discover=False)
    assert [record.disposition for record in report.records if record.item_id == item_id] == ["validation_failed"]
    assert _remake_reason(config, item_id) is None
    assert not _keep(config, item_id, item)["ok"]
    assert _status(config, item_id) == "encoded"


def test_copy_inside_the_file_band_with_its_retained_tracks_publishes(config: MediaforceConfig) -> None:
    item_id, item = _encoder_size_record(config, "tv/Show/Season 1/fits.mkv", lower=1, upper=3)
    item["stream_budget_ledger"] = {"size_goal": item["resolved_operator_intent"]["size_goal"]}
    item["resolved_operator_intent"] = {
        "size_goal": {"target_size_bytes": 1, "final_lower_bound_bytes": 1, "final_upper_bound_bytes": 2}
    }
    manifest = config.paths.project_root / f"manifest-{item_id}.json"
    manifest.write_text(json.dumps({"run_id": f"run-{item_id}", "items": [item]}), encoding="utf-8")
    _run(config)
    assert _status(config, item_id) == "promoted"
    assert Path(item["source_path"]).read_bytes() == b"av1"


def _restage(config: MediaforceConfig, item_id: int, item: dict[str, Any]) -> None:
    """Leave a new copy of an existing file, the way the queue does after it is made again."""
    staged = Path(config.media["staging_root"]) / item["rel_path"]
    staged.write_bytes(b"av1")
    with open_db(config.paths.db_path) as connection:
        connection.execute(
            staged_artifacts.insert().values(
                library_item_id=item_id,
                manifest_run_id=f"run-{item_id}",
                manifest_path=str(config.paths.project_root / f"manifest-{item_id}.json"),
                item_index=0,
                encode_origin="queue",
                staging_path=str(staged),
                staging_size_bytes=staged.stat().st_size,
                staging_mtime_ns=staged.stat().st_mtime_ns,
                source_fingerprint=item["source_fingerprint"],
                validation_json="{}",
                updated_at=timestamp(),
            )
        )
        connection.execute(library_items.update().where(library_items.c.id == item_id).values(status="encoded"))
        connection.commit()


@pytest.mark.parametrize("reason", [size_held.OVER_SIZE_KEEP_REASON, size_held.CHECK_FAILED_KEEP_REASON])
def test_kept_original_settles_the_file_while_its_failed_copy_cannot_be_removed(
    config: MediaforceConfig, reason: str
) -> None:
    with patch.object(size_held, "_remove_finished_output", return_value=False):
        if reason == size_held.OVER_SIZE_KEEP_REASON:
            item_id, item = _encoder_size_record(config, "tv/Show/Season 1/too-big.mkv", lower=1, upper=2)
            _run(config)
        else:
            item_id, item, _ = _stage(config, "tv/Show/Season 1/broken.mkv")
            with patch("mediaforce.execution.probe_media", return_value=replace(_probe(), video_codec="h264")):
                delivery.publish_checked_files_once(
                    config, load_calibration_state=lambda _config, _prefix: _approval(), remake_files=_no_remake
                )
            assert size_held.keep_original_after_failed_checks(
                config, item_id, failed_attempts=delivery.CHECK_FAILURE_ATTEMPT_LIMIT, now_iso=timestamp
            )

    assert _kept_reason(config, item_id) == reason
    assert (Path(config.media["staging_root"]) / item["rel_path"]).exists()
    assert Path(item["source_path"]).read_bytes() == b"original media file"
    payload = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)
    assert payload is not None
    [episode] = payload["files"]
    assert (episode["stage"], episode["wait_reason"]) == ("kept_original", None)
    assert episode["kept_reason"] == reason
    assert _remake_reason(config, item_id) is None
    assert not _keep(config, item_id, item)["ok"]


def _kept_reason(config: MediaforceConfig, item_id: int) -> str | None:
    with open_db(config.paths.db_path) as connection:
        if not library_item_ids_kept_original(connection, [item_id]):
            return None
        return connection.execute(
            select(motion_keep_decisions.c.reason_code).where(motion_keep_decisions.c.library_item_id == item_id)
        ).scalar_one()


def test_failed_check_is_made_again_until_the_limit_then_the_original_is_kept(config: MediaforceConfig) -> None:
    item_id, item, staged = _stage(config, "tv/Show/Season 1/broken.mkv")
    queued, remake = _queueing_remake(config)

    for attempt in range(1, delivery.CHECK_FAILURE_ATTEMPT_LIMIT + 1):
        with patch("mediaforce.execution.probe_media", return_value=replace(_probe(), video_codec="h264")):
            delivery.publish_checked_files_once(
                config, load_calibration_state=lambda _config, _prefix: _approval(), remake_files=remake
            )
        assert not staged.exists()
        assert Path(item["source_path"]).read_bytes() == b"original media file"
        if attempt < delivery.CHECK_FAILURE_ATTEMPT_LIMIT:
            assert queued == [[item_id]] * attempt
            assert _status(config, item_id) == "planned"
            assert _kept_reason(config, item_id) is None
            _restage(config, item_id, item)

    assert len(queued) == delivery.CHECK_FAILURE_ATTEMPT_LIMIT - 1
    assert _kept_reason(config, item_id) == size_held.CHECK_FAILED_KEEP_REASON
    with open_db(config.paths.db_path) as connection:
        assert connection.execute(
            select(staged_artifacts.c.library_item_id).where(staged_artifacts.c.library_item_id == item_id)
        ).first() is None
    payload = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)
    assert payload is not None
    [episode] = payload["files"]
    assert episode["stage"] == "kept_original"
    with open_db(config.paths.db_path) as connection:
        # A changed source lapses the keep, so the new source is worked on like any other file.
        connection.execute(library_items.update().where(library_items.c.id == item_id).values(fingerprint="new"))
        connection.commit()
    assert _kept_reason(config, item_id) is None


def test_failed_copy_waiting_to_be_made_again_does_not_wait_on_the_owner(config: MediaforceConfig) -> None:
    item_id, _, staged = _stage(config, "tv/Show/Season 1/broken.mkv")

    with patch("mediaforce.execution.probe_media", return_value=replace(_probe(), video_codec="h264")):
        delivery.publish_checked_files_once(
            config, load_calibration_state=lambda _config, _prefix: _approval(), remake_files=_remake_refused
        )

    assert staged.exists()
    assert _status(config, item_id) == "encoded"
    with open_db(config.paths.db_path) as connection:
        [state] = build_folder_workflow_state(connection, "tv/Show/Season 1").items
    assert state.lane != "blocked"
    payload = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)
    assert payload is not None
    [episode] = payload["files"]
    assert (episode["stage"], episode["validation"]) == ("waiting", "remaking")


def test_failed_copy_whose_remake_is_always_refused_goes_to_the_owner(config: MediaforceConfig) -> None:
    item_id, _, staged = _stage(config, "tv/Show/Season 1/broken.mkv")
    refusals = []

    def refuse(prefix: str, ids: Any) -> dict[str, Any]:
        refusals.append(ids)
        # No approved sample governs the season anymore, so making it again is refused every time.
        return size_held.remake_staged_files(
            config, prefix, ids, now_iso=timestamp, queue_items=_queue_nothing,
            current_approval=lambda _prefix: None, retry_failed_check=True,
        )

    with patch("mediaforce.execution.probe_media", return_value=replace(_probe(), video_codec="h264")):
        for attempt in range(delivery.UNKNOWN_FAILURE_RETRY_LIMIT + 2):
            later = attempt * delivery.PUBLISH_RETRY_DELAY_SECONDS * (delivery.UNKNOWN_FAILURE_RETRY_LIMIT + 1)
            with patch.object(delivery.time, "time", return_value=later):
                delivery.publish_checked_files_once(
                    config, load_calibration_state=lambda _config, _prefix: _approval(), remake_files=refuse
                )

    assert len(refusals) == delivery.UNKNOWN_FAILURE_RETRY_LIMIT
    assert staged.exists()
    payload = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)
    assert payload is not None
    [episode] = payload["files"]
    assert (episode["stage"], episode["validation"]) == ("needs_you", "failed")
    assert episode["wait_reason"] == {"code": "not_made_again", "blockers": ["approval_missing"]}


def test_failed_copy_removed_but_not_queued_keeps_why_the_queue_refused_it(config: MediaforceConfig) -> None:
    item_id, _, staged = _stage(config, "tv/Show/Season 1/broken.mkv")

    def queue_refuses(_prefix: str, _mode: str, _ids: Any, _approval: dict[str, Any]) -> dict[str, Any]:
        return {"ok": False, "message": "The queue is closed."}

    def remake(prefix: str, ids: Any) -> dict[str, Any]:
        return size_held.remake_staged_files(
            config, prefix, ids, now_iso=timestamp, queue_items=queue_refuses,
            current_approval=lambda _prefix: {"approval": "current"}, retry_failed_check=True,
        )

    with patch("mediaforce.execution.probe_media", return_value=replace(_probe(), video_codec="h264")):
        delivery.publish_checked_files_once(
            config, load_calibration_state=lambda _config, _prefix: _approval(), remake_files=remake
        )

    assert not staged.exists()
    with open_db(config.paths.db_path) as connection:
        saved = connection.execute(
            select(staged_artifacts.c.validation_json).where(staged_artifacts.c.library_item_id == item_id)
        ).scalar_one()
    assert not_remade_blockers(saved) == ["copy_removed_not_queued", "queue_refused"]


def test_a_remake_that_fails_before_removal_reaches_the_owner_with_its_reason(config: MediaforceConfig) -> None:
    _stage(config, "tv/Show/Season 1/broken.mkv")

    def remake(prefix: str, ids: Any) -> dict[str, Any]:
        return size_held.remake_staged_files(
            config, prefix, ids, now_iso=timestamp, queue_items=_queue_nothing,
            current_approval=lambda _prefix: {"approval": "current"}, retry_failed_check=True,
        )

    with (patch("mediaforce.execution.probe_media", return_value=replace(_probe(), video_codec="h264")),
          patch("mediaforce.encoding.size_held.save_remake_intent", side_effect=RuntimeError("disk full"))):
        for attempt in range(delivery.UNKNOWN_FAILURE_RETRY_LIMIT + 1):
            later = attempt * delivery.PUBLISH_RETRY_DELAY_SECONDS * (delivery.UNKNOWN_FAILURE_RETRY_LIMIT + 1)
            with patch.object(delivery.time, "time", return_value=later):
                delivery.publish_checked_files_once(
                    config, load_calibration_state=lambda _config, _prefix: _approval(), remake_files=remake
                )

    payload = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)
    assert payload is not None
    [episode] = payload["files"]
    assert episode["wait_reason"] == {"code": "not_made_again", "blockers": ["recovery_failed"]}


def test_failed_copy_waits_for_running_work_without_going_to_the_owner(config: MediaforceConfig) -> None:
    item_id, _, staged = _stage(config, "tv/Show/Season 1/broken.mkv")

    def busy(_prefix: str, _ids: Any) -> dict[str, Any]:
        return {"ok": False, "left_out": [{"library_item_id": item_id, "reason": "Still compressing.", "busy": True}]}

    with patch("mediaforce.execution.probe_media", return_value=replace(_probe(), video_codec="h264")):
        for attempt in range(delivery.UNKNOWN_FAILURE_RETRY_LIMIT + 2):
            later = attempt * (delivery.PUBLISH_RETRY_DELAY_SECONDS + 1)
            with patch.object(delivery.time, "time", return_value=later):
                delivery.publish_checked_files_once(
                    config, load_calibration_state=lambda _config, _prefix: _approval(), remake_files=busy
                )

    assert staged.exists()
    payload = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)
    assert payload is not None
    [episode] = payload["files"]
    assert (episode["stage"], episode["validation"]) == ("waiting", "remaking")


def test_failed_copy_that_went_missing_is_made_again_instead_of_waiting_forever(config: MediaforceConfig) -> None:
    item_id, _, staged = _stage(config, "tv/Show/Season 1/broken.mkv")
    queued, remake = _queueing_remake(config)

    with patch("mediaforce.execution.probe_media", return_value=replace(_probe(), video_codec="h264")):
        delivery.publish_checked_files_once(
            config, load_calibration_state=lambda _config, _prefix: _approval(), remake_files=_remake_refused
        )
    # A removal that reported failure can still have taken the copy, as a remote computer's did.
    staged.unlink()
    later = delivery.time.time() + delivery.PUBLISH_RETRY_DELAY_SECONDS * (delivery.UNKNOWN_FAILURE_RETRY_LIMIT + 1)
    with patch.object(delivery.time, "time", return_value=later):
        delivery.publish_checked_files_once(
            config, load_calibration_state=lambda _config, _prefix: _approval(), remake_files=remake
        )

    assert queued == [[item_id]]
    assert _status(config, item_id) == "planned"


@pytest.mark.parametrize(("refusal", "reaches_owner"), [("copy_in_use", False), ("remote_settings_missing", True)])
def test_only_a_copy_still_in_use_keeps_waiting_without_the_owner(
    config: MediaforceConfig, refusal: str, reaches_owner: bool,
) -> None:
    _stage(config, "tv/Show/Season 1/broken.mkv")

    def remake(prefix: str, ids: Any) -> dict[str, Any]:
        return size_held.remake_staged_files(
            config, prefix, ids, now_iso=timestamp, queue_items=_queue_nothing,
            current_approval=lambda _prefix: {"approval": "current"}, retry_failed_check=True,
        )

    with (patch("mediaforce.execution.probe_media", return_value=replace(_probe(), video_codec="h264")),
          patch("mediaforce.encoding.size_held.staged_output_cleanup_refusal", return_value=(refusal, "Not yet."))):
        for attempt in range(delivery.UNKNOWN_FAILURE_RETRY_LIMIT + 1):
            later = attempt * delivery.PUBLISH_RETRY_DELAY_SECONDS * (delivery.UNKNOWN_FAILURE_RETRY_LIMIT + 1)
            with patch.object(delivery.time, "time", return_value=later):
                delivery.publish_checked_files_once(
                    config, load_calibration_state=lambda _config, _prefix: _approval(), remake_files=remake
                )

    payload = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)
    assert payload is not None
    [episode] = payload["files"]
    assert (episode["stage"] == "needs_you") is reaches_owner
    if reaches_owner:
        assert episode["wait_reason"]["blockers"] == [refusal]


def test_window_close_leaves_the_next_finished_file_for_the_next_pass(config: MediaforceConfig) -> None:
    first, *_ = _stage(config, "tv/Show/Season 1/e1.mkv")
    second, *_ = _stage(config, "tv/Show/Season 1/e2.mkv")
    opened = True
    published: list[int] = []

    def finish_current(_connection: DBClient, _config: MediaforceConfig, item_id: int, *_args: object) -> None:
        nonlocal opened
        published.append(item_id)
        opened = False

    with patch("mediaforce.encoding.automatic_publish.controller_work_allowed", side_effect=lambda _config: opened), patch.object(
        delivery, "_try_publish_file", side_effect=finish_current
    ):
        delivery.publish_checked_files_once(config, load_calibration_state=lambda *_args: None, remake_files=lambda *_args: {})
    assert published == [first]
    assert second not in published


def test_publication_window_wait_is_shown_and_clears_without_a_database_write(config: MediaforceConfig) -> None:
    from datetime import UTC, datetime

    from mediaforce.hosts.work_window import CONTROLLER_WORK_WINDOW_WAIT

    _stage(config, "tv/Show/Season 1/e1.mkv")
    configure_controller_night(config)
    with controller_clock(datetime(2026, 10, 29, 9, tzinfo=UTC)) as clock:
        waiting = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)
        assert waiting is not None
        [file] = waiting["files"]
        assert file["stage"] == "waiting"
        assert file["wait_reason"] == {"code": CONTROLLER_WORK_WINDOW_WAIT}
        assert not file["additional_wait_reasons"]
        clock.now.return_value = datetime(2026, 10, 30, 4, tzinfo=UTC)
        resumed = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)
        assert resumed is not None
        [file] = resumed["files"]
        assert file["stage"] == "checking"
        assert {"code": CONTROLLER_WORK_WINDOW_WAIT} not in file["additional_wait_reasons"]


def test_publication_window_wait_also_lists_a_controller_storage_hold(config: MediaforceConfig) -> None:
    from datetime import UTC, datetime

    from mediaforce.hosts.work_window import CONTROLLER_WORK_WINDOW_WAIT

    _stage(config, "tv/Show/Season 1/e1.mkv")
    configure_controller_night(config)
    hold = "Controller storage: Storage at /Volumes/media is unavailable. Reconnect storage in Finder."
    with controller_clock(datetime(2026, 10, 29, 9, tzinfo=UTC)), patch(
        "mediaforce.encoding.episode_progress.controller_storage_admission_issue", return_value=hold,
    ):
        [file] = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)["files"]  # type: ignore[index]
    assert file["wait_reason"] == {"code": CONTROLLER_WORK_WINDOW_WAIT}
    assert file["additional_wait_reasons"] == [{"code": "storage_reconnect"}]


@pytest.mark.parametrize("origin,needs_owner", [("calibration", False), ("cli-review", False), ("queue", True)])
def test_local_window_does_not_promise_to_publish_samples_or_files_needing_a_decision(
        config: MediaforceConfig, origin: str, needs_owner: bool,
) -> None:
    from datetime import UTC, datetime

    from mediaforce.hosts.work_window import CONTROLLER_WORK_WINDOW_WAIT

    item_id, *_ = _stage(config, "tv/Show/Season 1/e1.mkv", origin=origin)
    if needs_owner:
        with open_db(config.paths.db_path) as connection:
            connection.execute(staged_artifacts.update().where(staged_artifacts.c.library_item_id == item_id).values(
                validation_json=json.dumps({"passed": True, "automatic_publish": {"state": "unsafe"}}),
            ))
    configure_controller_night(config)
    with controller_clock(datetime(2026, 10, 29, 9, tzinfo=UTC)):
        facts = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)
    assert facts is not None
    [file] = facts["files"]
    assert {"code": CONTROLLER_WORK_WINDOW_WAIT} not in file["additional_wait_reasons"]
    if needs_owner:
        assert file["stage"] == "needs_you"


def test_no_future_local_window_is_reported_without_promising_an_automatic_restart(config: MediaforceConfig) -> None:
    from mediaforce.encoding.episode_progress import CONTROLLER_WORK_WINDOW_DISABLED

    _stage(config, "tv/Show/Season 1/e1.mkv")
    config.raw["remote_hosts"] = [{"host": "localhost", "mode": "local", "schedule_profile": "never"}]
    facts = item_payload(config, "tv/Show/Season 1", sound=lambda *_args: None)
    assert facts is not None
    [file] = facts["files"]
    assert file["stage"] == "waiting"
    assert {"code": CONTROLLER_WORK_WINDOW_DISABLED} in file["additional_wait_reasons"]


def test_changed_work_hours_stop_the_next_file(config: MediaforceConfig) -> None:
    from datetime import UTC, datetime

    first, *_ = _stage(config, "tv/Show/Season 1/e1.mkv")
    second, *_ = _stage(config, "tv/Show/Season 1/e2.mkv")
    closed = replace(config, raw=dict(config.raw))
    configure_controller_night(closed)
    published: list[int] = []
    with controller_clock(datetime(2026, 10, 29, 9, tzinfo=UTC)), patch(
        "mediaforce.encoding.automatic_publish.load_config", side_effect=[config, closed]
    ), patch.object(delivery, "_try_publish_file", side_effect=lambda _db, _config, item_id, *_args: published.append(item_id)):
        delivery.publish_checked_files_once(config, load_calibration_state=lambda *_args: None, remake_files=lambda *_args: {})
    assert published == [first]
    assert second not in published


def _look(*, keep_full_height: bool) -> dict[str, Any]:
    """The live action look's approval, which differs only in its 4K choice."""
    look = {**_approval(), "kind": "live_action", "kind_approved_at": timestamp(),
            "sample_item": {"resolved_operator_intent": {"request": {"compression_intent": "balanced"}}}}
    return {**look, "keep_full_height": True} if keep_full_height else look


class _LookGoverns:
    """A loader under which the look's approval governs every file, as it does a never-sampled season or movie."""

    def __init__(self, look: dict[str, Any]) -> None:
        self.look = look

    def __call__(self, _config: MediaforceConfig, _prefix: str) -> dict[str, Any] | None:
        return None

    def kind_approval(self, _config: MediaforceConfig, rel_path: str) -> EffectiveApproval:
        return EffectiveApproval(Path(rel_path).parent.as_posix(), self.look, production_approval_contract(self.look), kind="live_action")


def _made_under(config: MediaforceConfig, item_id: int, item: dict[str, Any], approval: dict[str, Any]) -> None:
    manifest_path = config.paths.project_root / f"manifest-{item_id}.json"
    manifest_path.write_text(json.dumps({"run_id": f"run-{item_id}", "items": [item],
                                         "selection": {"production_approval_contract": production_approval_contract(approval)}}))


@pytest.mark.parametrize("rel_path", ["tv/Show/Season 1/one.mkv", "movies/Title (2000)/Title.mkv"])
@pytest.mark.parametrize("keep_before", [False, True])
def test_a_copy_made_before_the_looks_4k_choice_changed_is_made_again_never_published_under_the_old_choice(
    config: MediaforceConfig, rel_path: str, keep_before: bool,
) -> None:
    item_id, item, staged = _stage(config, rel_path, checked=True)
    _made_under(config, item_id, item, _look(keep_full_height=keep_before))
    current = _look(keep_full_height=not keep_before)
    queued: list[tuple[list[int], dict[str, Any]]] = []

    def queue_items(_prefix: str, _mode: str, ids: Any, approval: dict[str, Any]) -> dict[str, Any]:
        queued.append((list(ids), approval))
        return {"ok": True, "queued_library_item_ids": list(ids)}

    def remake_superseded(prefix: str, ids: Any) -> dict[str, Any]:
        return size_held.remake_staged_files(config, prefix, ids, now_iso=timestamp, queue_items=queue_items,
                                             current_approval=lambda _prefix: production_approval_contract(current),
                                             superseded=True)

    load = _LookGoverns(current)
    with open_db(config.paths.db_path) as connection:
        # Publishing by hand never accepts it either.
        assert folder_actions._approved_staged_items(
            connection, config, [{"library_item_id": item_id, "rel_path": rel_path}], load_calibration_state_fn=load,
        )[0] == []
    with patch("mediaforce.execution.probe_media", return_value=_probe()):
        delivery.publish_checked_files_once(config, load_calibration_state=load, remake_files=_no_remake,
                                            remake_superseded=remake_superseded)

    assert Path(item["source_path"]).read_bytes() == b"original media file" and not staged.exists()
    assert queued == [([item_id], production_approval_contract(current))]
    assert _status(config, item_id) == "planned"
    # The copy made again under the current choice publishes; nothing asks the Director.
    _restage(config, item_id, item)
    _made_under(config, item_id, item, current)
    with patch("mediaforce.execution.probe_media", return_value=_probe()):
        delivery.publish_checked_files_once(config, load_calibration_state=load, remake_files=_no_remake,
                                            remake_superseded=remake_superseded)
    assert _status(config, item_id) == "promoted" and len(queued) == 1


def test_a_superseded_copy_whose_remake_keeps_being_refused_stops_and_is_never_published(config: MediaforceConfig) -> None:
    item_id, item, staged = _stage(config, "tv/Show/Season 1/one.mkv", checked=True)
    _made_under(config, item_id, item, _look(keep_full_height=False))
    asked: list[int] = []

    def refuse(_prefix: str, ids: Any) -> dict[str, Any]:
        asked.extend(ids)
        return {"ok": False, "left_out": [{"library_item_id": item_id, "reason": "The original is unreachable.",
                                           "codes": ["original_unreachable"]}]}

    with patch.object(delivery, "PUBLISH_RETRY_DELAY_SECONDS", 0), \
            patch("mediaforce.execution.probe_media", return_value=_probe()):
        for _ in range(delivery.UNKNOWN_FAILURE_RETRY_LIMIT + 2):
            delivery.publish_checked_files_once(config, load_calibration_state=_LookGoverns(_look(keep_full_height=True)),
                                                remake_files=_no_remake, remake_superseded=refuse)

    assert len(asked) == delivery.UNKNOWN_FAILURE_RETRY_LIMIT
    assert staged.exists() and _status(config, item_id) == "validated"
    with open_db(config.paths.db_path) as connection:
        validation = connection.execute(select(staged_artifacts.c.validation_json)
                                        .where(staged_artifacts.c.library_item_id == item_id)).scalar_one()
    assert not_remade_blockers(validation) == ["original_unreachable"]


def _hold_for_install(config: MediaforceConfig) -> Path:
    record = config.paths.db_path.parent / "runtime/update-intent.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text('{"phase": "installing", "to": "2"}')
    return record


def test_an_install_hold_keeps_every_library_change_waiting(config: MediaforceConfig) -> None:
    from mediaforce import execution
    from mediaforce.encoding.put_back_actions import put_original_back_action

    published_id, published, _ = _stage(config, "tv/Show/Season 1/published.mkv", checked=True)
    _run(config)
    _, waiting, _ = _stage(config, "tv/Show/Season 1/waiting.mkv", checked=True)
    backups = sorted(path for path in config.archive_root.rglob("*") if path.is_file())
    record = _hold_for_install(config)

    with open_db(config.paths.db_path) as connection, pytest.raises(PromotionWaiting, match="updating"):
        execution.promote_one_item(connection, config, waiting)
    put_back = put_original_back_action(config, "tv/Show/Season 1", published_id)
    cleanup = clear_archive_cleanup_action(config)

    assert put_back["ok"] is False and "updating" in put_back["message"]
    assert cleanup["ok"] is False and cleanup["removed_count"] == 0
    assert sorted(path for path in config.archive_root.rglob("*") if path.is_file()) == backups and backups
    assert Path(waiting["source_path"]).read_bytes() == b"original media file"
    assert Path(published["source_path"]).read_bytes() == b"av1"
    record.unlink()
    assert clear_archive_cleanup_action(config)["removed_count"] == len(backups)


@pytest.mark.parametrize("state", ["marked", "stopped", "running"])
def test_cancel_redo_releases_only_a_pending_seasons_backups(config: MediaforceConfig, state: str) -> None:
    from test_web_route_security import _route_endpoint
    from mediaforce.core.db_tables import season_redos
    from mediaforce.encoding.archive_cleanup import archive_cleanup_summary

    season = "tv/Show/Season 1"
    other = season + "0"
    _, episode, _ = _stage(config, f"{season}/one.mkv")
    _, sibling, _ = _stage(config, f"{other}/two.mkv")
    _run(config)
    with open_db(config.paths.db_path) as connection:
        connection.execute(season_redos.insert(), [{"prefix": season, "state": state}, {"prefix": other, "state": "marked"}])
    assert archive_cleanup_summary(config)["file_count"] == 0
    with patch.object(web_app, "load_config", return_value=config):
        action = _route_endpoint(web_app.create_app(config.paths.config_path), "/api/folders/{prefix:path}/cancel-redo", "POST")
    pending = state != "running"
    assert action(season).status_code == (200 if pending else 409)
    assert archive_cleanup_summary(config)["file_count"] == int(pending)
    with open_db(config.paths.db_path) as connection:
        reserved = set(connection.execute(select(season_redos.c.prefix)).scalars())
    assert reserved == ({other} if pending else {season, other})
    for file in (episode, sibling):
        assert Path(file["source_path"]).read_bytes() == b"av1"
        assert (config.archive_root / file["rel_path"]).read_bytes() == b"original media file"


def test_cleanup_keeps_marked_season_backups_including_later_publications(config: MediaforceConfig) -> None:
    from mediaforce.core.db_tables import season_redos
    from mediaforce.encoding.archive_cleanup import archive_cleanup_summary

    season = "tv/Futurama/Season 6"
    with open_db(config.paths.db_path) as connection:
        connection.execute(season_redos.insert().values(prefix=season, state="marked"))
    _, first, _ = _stage(config, f"{season}/one.mkv")
    _, later, _ = _stage(config, f"{season}/two.mkv")
    _, other, _ = _stage(config, "tv/Futurama/Season 60/one.mkv")
    _run(config)
    assert archive_cleanup_summary(config)["file_count"] == 1
    assert clear_archive_cleanup_action(config)["removed_count"] == 1
    assert not (config.archive_root / other["rel_path"]).exists()
    for episode in (first, later):
        assert (config.archive_root / episode["rel_path"]).read_bytes() == b"original media file"


@pytest.mark.parametrize("passes", [False, True])
def test_redo_only_replaces_the_current_copy_after_validation(config: MediaforceConfig, passes: bool) -> None:
    from mediaforce.core.db_tables import season_redos
    from mediaforce.core.utils import content_version_fingerprint
    from mediaforce.execution import promote_one_item, validate_one_item

    prefix = "tv/Futurama/Season 6"
    item_id, item, staged = _stage(config, f"{prefix}/episode.mkv")
    _run(config)
    current = Path(item["source_path"])
    original = config.archive_root / item["rel_path"]
    previous = current.read_bytes()
    with open_db(config.paths.db_path) as connection:
        connection.execute(season_redos.insert().values(prefix=prefix, state="running",
                           remaining_json=json.dumps({str(item_id): {}})))
        item.update(redo_backup=item["rel_path"], redo_original_path=str(current), redo_season=prefix,
                    redo_original_fingerprint=content_version_fingerprint(original, original.stat()))
        item["source_fingerprint"] = file_fingerprint(current, current.stat(), 60.0)
        calibration = _approval()
        calibration["sample_item"] = {"resolved_operator_intent": {"request": {
            "size_goal": {"mode": "normalized", "value_mb": 150, "reference_runtime_minutes": 45}}}}
        calibration["kind"] = "cartoon"
        kind_file = config.paths.web_state_dir / "kinds" / "cartoon.json"
        kind_file.parent.mkdir(parents=True, exist_ok=True)
        kind_file.write_text(json.dumps(calibration), encoding="utf-8")
        plan = config.paths.project_root / f"manifest-{item_id}.json"
        plan.write_text(json.dumps({"items": [item], "selection": {"production_approval_contract": production_approval_contract(calibration)}}),
                        encoding="utf-8")
        staged.write_bytes(b"v2" if passes else b"larger than the original input file")
        connection.execute(staged_artifacts.update().where(staged_artifacts.c.library_item_id == item_id).values(
            promoted_at=None, validated_at=None, validation_json="{}", staging_size_bytes=staged.stat().st_size,
            staging_mtime_ns=staged.stat().st_mtime_ns))
        with patch("mediaforce.execution.probe_media", return_value=_probe()):
            assert validate_one_item(connection, config, item)["passed"] is passes
            if passes:
                promote_one_item(connection, config, item)
            else:
                with pytest.raises(RuntimeError, match="must be validated"):
                    promote_one_item(connection, config, item)
    assert current.read_bytes() == (b"v2" if passes else previous)
    assert original.read_bytes() == b"original media file"
    if passes:
        assert previous in [path.read_bytes() for path in original.parent.iterdir() if path != original]
        from mediaforce.encoding.put_back_actions import put_original_back_action
        with patch("mediaforce.encoding.put_back_actions.probe_media", return_value=_probe()):
            assert put_original_back_action(config, prefix, item_id)["ok"]
        assert current.read_bytes() == b"original media file"
    with open_db(config.paths.db_path) as connection:
        assert (connection.execute(select(season_redos.c.state)).first() is None) is passes


def test_redo_check_failure_restores_published_backup_and_finishes_beside_a_sibling(config: MediaforceConfig) -> None:
    from mediaforce.core.db_tables import season_redos
    from mediaforce.encoding.put_back_actions import put_original_back_action
    from mediaforce.encoding.redo_actions import remaining_redo_files

    prefix = "tv/Futurama/Season 6"
    item_id, item, stage = _stage(config, f"{prefix}/episode.mkv")
    sibling, _, _ = _stage(config, f"{prefix}/other.mkv")
    _run(config)
    current = Path(item["source_path"])
    previous = current.read_bytes()
    original = config.archive_root / item["rel_path"]
    with open_db(config.paths.db_path) as connection:
        connection.execute(season_redos.insert().values(prefix=prefix, state="running"))
        redo = connection.execute(select(season_redos)).mappings().one()
        remaining = remaining_redo_files(connection, prefix, redo)
        connection.execute(season_redos.update().values(remaining_json=json.dumps(remaining)))
        stage.write_bytes(b"failed candidate")
        connection.execute(staged_artifacts.update().where(staged_artifacts.c.library_item_id == item_id).values(
            promoted_at=None, archived_source_path=None, validated_at=timestamp(), validation_json='{"passed":false}'))
    assert not size_held.keep_original_after_failed_checks(config, item_id, failed_attempts=2, now_iso=timestamp)
    assert current.read_bytes() == previous
    with open_db(config.paths.db_path) as connection:
        rolled_back = connection.execute(select(staged_artifacts).where(staged_artifacts.c.library_item_id == item_id)).mappings().one()
        assert rolled_back["promoted_at"] and rolled_back["archived_source_path"] == str(original)
        assert set(json.loads(connection.execute(select(season_redos.c.remaining_json)).scalar_one())) == {str(sibling)}
    with patch("mediaforce.encoding.put_back_actions.probe_media", return_value=_probe()):
        assert put_original_back_action(config, prefix, item_id)["ok"]
    assert current.read_bytes() == b"original media file"


def test_upgrade_protects_the_requested_season_after_its_queue_history_is_gone(config: MediaforceConfig) -> None:
    from alembic import command
    from mediaforce.core.db import reset_engine_cache
    from mediaforce.core.db_migrations import _alembic_config, _alembic_script_location
    from mediaforce.encoding.archive_cleanup import archive_cleanup_summary

    selected = "tv/Futurama (1999)/Season 06/episode.mkv"
    _stage(config, selected)
    _stage(config, "tv/Futurama (1999)/Season 60/episode.mkv")
    _run(config)
    reset_engine_cache()
    with _alembic_script_location() as location:
        command.downgrade(_alembic_config(config.paths.db_path, location), "20261124_0032")
    assert archive_cleanup_summary(config)["file_count"] == 1
    assert clear_archive_cleanup_action(config)["removed_count"] == 1
    assert (config.archive_root / selected).read_bytes() == b"original media file"
