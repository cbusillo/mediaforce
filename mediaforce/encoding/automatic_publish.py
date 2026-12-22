import json
import logging
import subprocess
import threading
import time
from collections.abc import Callable, Collection
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import insert, or_, select, update
from sqlalchemy.exc import OperationalError

from mediaforce.core.config import MediaforceConfig, load_config
from mediaforce.core.db import DBClient, DBRow, open_db
from mediaforce.core.db_tables import item_events, library_items, staged_artifacts
from mediaforce.core.media_storage import probe_media_path
from mediaforce.core.type_defs import object_dict, object_list
from mediaforce.core.utils import file_fingerprint, timestamp
from mediaforce.encoding.encode_queue import load_active_encode_jobs_for_prefix, load_queue_state
from mediaforce.encoding.delivery_lock import archive_activity, delivery_lock
from mediaforce.encoding.staging import (
    PUBLISH_COPY_UNVERIFIED, UNVERIFIED_COPY_REASON, PromotionRestoreError, PromotionWaiting, UnverifiedStagedCopy,
    recover_pending_delivery,
)
from mediaforce.execution import promote_one_item, validate_one_item
from mediaforce.library.background_work import background_work_is_paused
from mediaforce.library.motion_keep_state import title_is_kept
from mediaforce.library.item_presence import LIBRARY_ITEM_PRESENT, library_item_is_missing
from mediaforce.library.source_evidence import pending_source_operation
from mediaforce.library.staged_integrity import StagedIntegrityRecord, reconcile_staged_copy, staged_integrity_report
from mediaforce.library.staged_validation import AUTOMATIC_PUBLISH_ORIGINS, NOT_REMADE_AFTER_FAILED_CHECK, PUBLISH_ACTION_WAITS, REMAKING_AFTER_FAILED_CHECK, \
    publish_stop_awaits_owner, \
    missed_only_final_size, missed_only_over_final_size, staged_validation_outcome
from mediaforce.encoding.folder_actions import production_action_blocker
from mediaforce.hosts.work_window import controller_work_allowed
from mediaforce.ops.runtime_install import update_hold_reason
from mediaforce.encoding.redo_actions import run_approval
from mediaforce.tuning.production_approval import (
    LoadCalibrationState,
    production_approval_matches,
    superseded_by_kind,
)
from mediaforce.encoding.size_held import OVER_SIZE_KEEP_REASON, keep_original_after_failed_checks


LOGGER = logging.getLogger(__name__)
UNKNOWN_FAILURE_RETRY_LIMIT = 3
# Copies of one source that may fail their check, the first encode included, before its original is kept.
CHECK_FAILURE_ATTEMPT_LIMIT = 3
PUBLISH_RETRY_DELAY_SECONDS = 30
MAX_PUBLISH_RETRY_DELAY_SECONDS = 30 * 60
MAX_PUBLISH_ACTION_RETRY_DELAY_SECONDS = 5 * 60

RemakeFilesFn = Callable[[str, Collection[int]], dict[str, Any]]


def publish_checked_files_once(
    config: MediaforceConfig,
    *,
    load_calibration_state: LoadCalibrationState,
    remake_files: RemakeFilesFn,
    stop_event: threading.Event | None = None,
    remake_superseded: RemakeFilesFn | None = None,
) -> None:
    """Check and publish each finished production file; temporary holds retry next pass.

    A copy that fails its check is made again through ``remake_files`` until the attempt limit, then kept original.
    A copy made under a kind's approval that has since changed is made again through ``remake_superseded``.
    """
    if not controller_work_allowed(config) or update_hold_reason(config.paths.db_path.parent):
        # An unfinished app update holds new publication; one already holding its delivery lock finishes first.
        return
    with open_db(config.paths.db_path) as connection:
        if _publishing_is_paused(connection):
            return
        item_ids = list(
            connection.execute(
                select(staged_artifacts.c.library_item_id)
                .join(
                    library_items,
                    library_items.c.id == staged_artifacts.c.library_item_id,
                )
                .where(staged_artifacts.c.promoted_at.is_(None))
                .where(library_items.c.status.in_(("encoded", "validated")))
                .where(LIBRARY_ITEM_PRESENT, ~title_is_kept(library_items.c.rel_path))
                .where(
                    or_(
                        staged_artifacts.c.encode_origin.is_(None),
                        staged_artifacts.c.encode_origin.not_in(
                            ("calibration", "cli-review")
                        ),
                    )
                )
                .order_by(staged_artifacts.c.library_item_id)
            ).scalars()
        )
    for item_id in item_ids:
        config = load_config(config.paths.config_path)
        if (stop_event is not None and stop_event.is_set()) or not controller_work_allowed(config) \
                or update_hold_reason(config.paths.db_path.parent):
            break
        with delivery_lock(config.paths.db_path, item_id, blocking=False) as acquired:
            if not acquired:
                continue
            if update_hold_reason(config.paths.db_path.parent):
                break
            with open_db(config.paths.db_path) as connection:
                if _publishing_is_paused(connection):
                    break
                _try_publish_file(
                    connection, config, item_id, load_calibration_state, remake_files, stop_event, remake_superseded
                )


def _publishing_is_paused(connection: DBClient) -> bool:
    return bool(load_queue_state(connection)["is_paused"]) or background_work_is_paused(connection)


def _try_publish_file(
    connection: DBClient,
    config: MediaforceConfig,
    item_id: int,
    load_calibration_state: LoadCalibrationState,
    remake_files: RemakeFilesFn,
    stop_event: threading.Event | None,
    remake_superseded: RemakeFilesFn | None = None,
) -> None:
    try:
        saved = connection.execute(
            select(staged_artifacts.c.validation_json).where(
                staged_artifacts.c.library_item_id == item_id
            )
        ).scalar_one_or_none()
    except OperationalError:
        connection.rollback()
        LOGGER.exception("Could not read the publishing state for item %s; the next pass will retry it", item_id)
        return
    failure_attempts = 0
    try:
        previous = object_dict(object_dict(json.loads(saved or "{}")).get("automatic_publish"))
        if publish_stop_awaits_owner(previous) or float(previous.get("retry_after") or 0) > time.time():
            return
        if previous.get("error") != "OperationalError":
            failure_attempts = int(previous.get("failure_attempts") or 0)
        _publish_file(connection, config, item_id, load_calibration_state, remake_files, stop_event, remake_superseded)
    except PromotionRestoreError:
        LOGGER.exception("Automatic publish could not restore item %s", item_id)
        connection.rollback()
        _record_wait(
            connection,
            item_id,
            "unsafe",
            "Publishing could not put the files back. Inspect and restore this file before using the manual publish override.",
        )
    except PromotionWaiting as exc:
        connection.rollback()
        reason = (
            "Waiting for enough free space or a storage reservation. Mediaforce will retry this file."
            if exc.reason_code == "space_reserve"
            else str(exc)
        )
        _record_wait(connection, item_id, "waiting", reason)
    except UnverifiedStagedCopy:
        connection.rollback()
        _record_wait(connection, item_id, PUBLISH_COPY_UNVERIFIED, UNVERIFIED_COPY_REASON)
    except OperationalError:
        LOGGER.exception("Database unavailable during automatic publishing for item %s", item_id)
        connection.rollback()
        try:
            _record_wait(connection, item_id, "waiting", "Waiting for Mediaforce’s records. It will retry this file.")
        except OperationalError:
            connection.rollback()
            LOGGER.warning("Could not save the database wait for item %s; the next pass will retry it", item_id)
    except FileExistsError:
        connection.rollback()
        _record_wait(
            connection,
            item_id,
            "destination",
            "A different file is already at its place in the library.",
        )
    except FileNotFoundError as exc:
        connection.rollback()
        reachable_parent = bool(exc.filename and probe_media_path(Path(exc.filename).parent).is_dir)
        reason = (
            "A required file is missing from a reachable folder. Inspect the original and saved work before replacing it."
            if reachable_parent
            else "Storage or a required file is unavailable. Mediaforce will retry this file."
        )
        _record_wait(connection, item_id, "waiting", reason)
    # A read that times out is almost always storage that stalled, which a stat cannot detect; keep waiting on it.
    except (OSError, subprocess.TimeoutExpired) as exc:
        connection.rollback()
        _record_wait(
            connection,
            item_id,
            "waiting",
            "Reading this file timed out. Mediaforce will retry this file."
            if isinstance(exc, subprocess.TimeoutExpired)
            else "Storage or a required file is unavailable. Mediaforce will retry this file.",
        )
    except Exception as exc:
        LOGGER.exception("Automatic check or publish failed for item %s", item_id)
        connection.rollback()
        failure_attempts += 1
        exhausted = failure_attempts >= UNKNOWN_FAILURE_RETRY_LIMIT
        _record_wait(
            connection,
            item_id,
            "failed" if exhausted else "waiting",
            "Automatic publishing paused after retrying. Inspect this file, then use the manual check or publish override."
            if exhausted
            else "Mediaforce could not check or publish this file. It will try again.",
            failure_attempts=failure_attempts,
            error=type(exc).__name__,
            retry_after=None
            if exhausted
            else time.time() + PUBLISH_RETRY_DELAY_SECONDS * failure_attempts,
        )


def _publish_file(
    connection: DBClient,
    config: MediaforceConfig,
    item_id: int,
    load_calibration_state: LoadCalibrationState,
    remake_files: RemakeFilesFn,
    stop_event: threading.Event | None,
    remake_superseded: RemakeFilesFn | None = None,
) -> None:
    stage = (
        connection.execute(
            select(staged_artifacts).where(
                staged_artifacts.c.library_item_id == item_id
            )
        )
        .mappings()
        .first()
    )
    source = (
        connection.execute(select(library_items).where(library_items.c.id == item_id, ~title_is_kept(library_items.c.rel_path)))
        .mappings()
        .first()
    )
    if (
        stage is None
        or source is None
        or stage["promoted_at"] is not None
        or stage["encode_origin"] in {"calibration", "cli-review"}
    ):
        return
    if source["status"] not in {"encoded", "validated"} or library_item_is_missing(source):
        return
    if stage["encode_origin"] not in AUTOMATIC_PUBLISH_ORIGINS:
        _record_wait(
            connection,
            item_id,
            "review",
            "This file's production origin is unknown. Check and publish it manually if it is a full replacement.",
        )
        return
    rel_path = str(source["rel_path"])
    blocker = production_action_blocker(config, rel_path)
    if blocker is not None:
        _record_wait(connection, item_id, "waiting", str(blocker["message"]))
        return
    # Folder parents coordinate children; only actual file jobs can still write this output.
    for job in load_active_encode_jobs_for_prefix(connection, rel_path):
        if job.get("job_kind") == "folder":
            continue
        owns_output = (
            str(job.get("job_id") or "") == str(stage["encode_job_id"] or "")
            or str(job.get("prefix") or "") == rel_path
        )
        try:
            active_manifest = object_dict(
                json.loads(Path(str(job["manifest_path"])).read_text(encoding="utf-8"))
            )
            active_items = object_list(active_manifest.get("items"))
            indexes = object_list(job.get("manifest_indexes")) or list(
                range(len(active_items))
            )
            if not active_items or any(
                not 0 <= int(index) < len(active_items) for index in indexes
            ):
                raise ValueError("File-job membership is incomplete")
            active_ids = {
                int(object_dict(active_items[int(index)]).get("library_item_id") or 0)
                for index in indexes
            }
            if any(active_id <= 0 for active_id in active_ids):
                raise ValueError("File-job identities are incomplete")
        except (OSError, ValueError, TypeError):
            if owns_output:
                _record_wait(
                    connection,
                    item_id,
                    "waiting",
                    "Its active job's saved work is unavailable. It will be checked when that job finishes.",
                )
                return
            continue
        if item_id in active_ids:
            _record_wait(
                connection,
                item_id,
                "waiting",
                "This file is still being made. It will be checked when it finishes.",
            )
            return
    if pending_source_operation(connection, item_id):
        with archive_activity(config.paths.db_path) as available:
            if not available:
                raise PromotionWaiting("Original backups are being cleaned. Mediaforce will retry this file.")
            recover_pending_delivery(connection, config, item_id)
    manifest = object_dict(json.loads(Path(str(stage["manifest_path"])).read_text(encoding="utf-8")))
    item = object_dict(object_list(manifest.get("items"))[int(stage["item_index"])])
    if int(item.get("library_item_id") or 0) != item_id or str(
        item.get("source_path")
    ) != str(source["source_path"]):
        _record_wait(
            connection,
            item_id,
            PUBLISH_COPY_UNVERIFIED,
            UNVERIFIED_COPY_REASON,
        )
        return
    reasons = []
    approval = run_approval(connection, config, item, load_calibration_state)
    approval_matches = production_approval_matches(approval, manifest, item)
    if not approval_matches:
        reasons.append(
            "This file needs a current matching sample approval before it can be published."
        )
    path = Path(str(source["source_path"]))
    fingerprint = file_fingerprint(path, path.stat(), source["duration_seconds"])
    original_changed = (
        fingerprint != item.get("source_fingerprint")
        or fingerprint != source["fingerprint"]
        or fingerprint != stage["source_fingerprint"]
    )
    if original_changed:
        reasons.append(
            "The original changed after this work was planned. Check it before making a replacement."
        )
    if (not approval_matches and not original_changed and remake_superseded is not None
            and superseded_by_kind(approval, manifest)):
        _remake_superseded_copy(connection, source, remake_superseded)
        return
    if reasons:
        _record_wait(connection, item_id, "original_changed" if original_changed else "approval", " ".join(reasons))
        return
    destination = path.with_suffix(f".{config.output_container}")
    other_sources = connection.execute(
        select(library_items.c.source_path).where(
            library_items.c.parent_dir == source["parent_dir"],
            library_items.c.id != item_id,
        )
    ).scalars()
    if any(
        Path(str(other)).with_suffix(destination.suffix) == destination
        and probe_media_path(Path(str(other))).exists_or_raise()
        for other in other_sources
    ):
        _record_wait(
            connection,
            item_id,
            "destination",
            "Another file would land in the same place. Choose the replacement before publishing either file.",
        )
        return
    record = _staged_record(connection, config, rel_path, item_id)
    if record.disposition == "drifted" and reconcile_staged_copy(connection, stage):
        record = _staged_record(connection, config, rel_path, item_id)
    # A failed copy that is already gone has nothing left to remove; it is made again like one still there.
    if record.disposition in {"validation_failed", "missing"} and _remake_or_keep_failed_copy(
        connection, config, source, remake_files
    ):
        return
    if record.disposition in {"size_held", "validation_failed"}:
        return
    if record.disposition not in {"unvalidated", "promotable"}:
        _record_integrity_hold(connection, item_id, record)
        return
    connection.commit()
    if stop_event is not None and stop_event.is_set():
        return
    if record.disposition == "unvalidated":
        result = validate_one_item(connection, config, item)
        if not result["passed"]:
            if _remake_or_keep_failed_copy(connection, config, source, remake_files):
                return
            return
    # Validation may repair a container. Check the resulting evidence before installing it.
    checked = _staged_record(connection, config, rel_path, item_id)
    if checked.disposition != "promotable":
        _record_integrity_hold(connection, item_id, checked)
        return
    connection.commit()
    if stop_event is not None and stop_event.is_set():
        return
    approval = run_approval(connection, config, item, load_calibration_state)
    if not production_approval_matches(approval, manifest, item):
        _record_wait(
            connection,
            item_id,
            "waiting",
            "The approval changed during checking. Review the current sample before publishing this file.",
        )
        return
    if file_fingerprint(path, path.stat(), source["duration_seconds"]) != fingerprint:
        _record_wait(
            connection,
            item_id,
            "original_changed",
            "The original changed during checking. Check it before making a replacement.",
        )
        return
    promote_one_item(connection, config, item)
    LOGGER.info("Published %s", rel_path)


def _staged_record(connection: DBClient, config: MediaforceConfig, rel_path: str, item_id: int) -> StagedIntegrityRecord:
    report = staged_integrity_report(connection, config, rel_path, discover=False, include_publish_reason=False)
    record = next((entry for entry in report.records if entry.item_id == item_id), None)
    if report.database_truncated or record is None:
        raise RuntimeError("This file's integrity record is unavailable")
    return record


def _record_integrity_hold(connection: DBClient, item_id: int, record: StagedIntegrityRecord) -> None:
    if record.disposition == "drifted":
        _record_wait(connection, item_id, PUBLISH_COPY_UNVERIFIED, UNVERIFIED_COPY_REASON)
    elif record.disposition == "missing":
        _record_wait(connection, item_id, "copy_missing", record.detail)
    else:
        _record_wait(connection, item_id, "waiting", record.detail)


def _remake_or_keep_failed_copy(
    connection: DBClient,
    config: MediaforceConfig,
    source: DBRow,
    remake_files: RemakeFilesFn,
) -> bool:
    """Make a copy that failed its check again, or keep the original once its attempts are used up.

    A copy whose only failed check is coming out over its size goal keeps its original at once: the same settings
    make the same file. One that missed only by coming out under it is left for the owner; False means nothing was
    done.
    """
    item_id = int(source["id"])
    saved = connection.execute(
        select(staged_artifacts.c.validation_json).where(
            staged_artifacts.c.library_item_id == item_id
        )
    ).scalar_one_or_none()
    if staged_validation_outcome(saved) not in {"failed", REMAKING_AFTER_FAILED_CHECK}:
        return False
    validation = object_dict(json.loads(str(saved)))
    if missed_only_over_final_size(validation):
        connection.commit()
        reason = keep_original_after_failed_checks(
            config, item_id, failed_attempts=1, now_iso=timestamp, reason_code=OVER_SIZE_KEEP_REASON
        )
        if reason:
            _record_wait(connection, item_id, "waiting", reason)
        return True
    if missed_only_final_size(validation):
        return False
    connection.commit()
    attempts = _failed_check_attempts(connection, source)
    if attempts >= CHECK_FAILURE_ATTEMPT_LIMIT:
        reason = keep_original_after_failed_checks(
            config, item_id, failed_attempts=attempts, now_iso=timestamp
        )
        if reason:
            _record_wait(connection, item_id, "waiting", reason)
        return True
    _remake_once(
        connection, item_id, remake_files(str(source["rel_path"]), [item_id]),
        remaking=(REMAKING_AFTER_FAILED_CHECK, "Its compressed copy didn't pass its check. Mediaforce will make it again when it can."),
        not_remade="Its compressed copy didn't pass its check, and Mediaforce couldn't make it again.",
    )
    return True


def _remake_superseded_copy(connection: DBClient, source: DBRow, remake: RemakeFilesFn) -> None:
    """Make a copy again under its kind's current approval; it is never published under the one it was made with."""
    connection.commit()
    _remake_once(
        connection, int(source["id"]), remake(str(source["rel_path"]), [int(source["id"])]),
        remaking=("waiting", "How this kind of content should look changed after this file was made. "
                             "Mediaforce will make it again when it can."),
        not_remade="How this kind of content should look changed after this file was made, "
                   "and Mediaforce couldn't make it again.",
    )


def _remake_once(
    connection: DBClient, item_id: int, result: dict[str, Any], *, remaking: tuple[str, str], not_remade: str,
) -> None:
    """Record how asking for a remake went: queued, refused for now, or refused too often to try again unseen."""
    if item_id in result.get("queued_library_item_ids", []):
        return
    saved = connection.execute(
        select(staged_artifacts.c.validation_json).where(staged_artifacts.c.library_item_id == item_id)
    ).scalar_one_or_none()
    refusal = next(
        (
            object_dict(file)
            for file in object_list(result.get("left_out"))
            if object_dict(file).get("library_item_id") == item_id
        ),
        {"reason": result.get("message")},
    )
    left_out = str(refusal.get("reason") or "")
    try:
        refusals = int(
            object_dict(object_dict(json.loads(str(saved or "{}"))).get("automatic_publish")).get("failure_attempts") or 0
        )
    except (ValueError, TypeError):
        refusals = 0
    # Work still running in the season clears by itself, so only a refusal that needs someone counts toward the owner.
    if not refusal.get("busy"):
        refusals += 1
    # A copy already removed but not queued, or a remake refused every time, needs the owner; it never loops unseen.
    removed = item_id in result.get("removed_library_item_ids", [])
    if removed or refusals >= UNKNOWN_FAILURE_RETRY_LIMIT:
        _record_wait(
            connection,
            item_id,
            NOT_REMADE_AFTER_FAILED_CHECK,
            f"{not_remade} {left_out}".strip(),
            failure_attempts=refusals,
            blockers=list(dict.fromkeys(
                (["copy_removed_not_queued"] if removed else []) + [str(code) for code in object_list(refusal.get("codes"))]
            )),
        )
        return
    state, reason = remaking
    _record_wait(
        connection,
        item_id,
        state,
        f"{reason} {left_out}".strip(),
        failure_attempts=refusals,
        retry_after=None if refusal.get("busy") else time.time() + PUBLISH_RETRY_DELAY_SECONDS * max(refusals, 1),
    )


def _failed_check_attempts(connection: DBClient, source: DBRow) -> int:
    """Copies of this source that failed a check other than their size goal.

    Each remake removes its copy's stage, so the count comes from the check history since the source last changed.
    """
    since = str(source["content_version_changed_at"] or source["discovered_at"] or "")
    checks = connection.execute(
        select(item_events.c.details_json).where(
            item_events.c.library_item_id == int(source["id"]),
            item_events.c.event_type == "validation_completed",
            item_events.c.created_at >= since,
        )
    ).scalars()
    return sum(
        1
        for raw in checks
        if staged_validation_outcome(raw) == "failed"
        and not missed_only_final_size(object_dict(json.loads(raw)))
    )


def _record_wait(
    connection: DBClient,
    item_id: int,
    state: str,
    reason: str,
    *,
    failure_attempts: int | None = None,
    retry_after: float | None = None,
    blockers: list[str] | None = None,
    error: str | None = None,
) -> None:
    """Save why a staged file is not published yet.

    ``blockers`` are codes for why a failed copy was not made again; ``error`` names an unknown failure's exception.
    """
    row = connection.execute(
        select(staged_artifacts.c.validation_json, staged_artifacts.c.updated_at).where(
            staged_artifacts.c.library_item_id == item_id
        )
    ).first()
    if row is None:
        return
    try:
        validation = object_dict(json.loads(row[0] or "{}"))
    except (ValueError, TypeError):
        validation = {"passed": False, "unreadable_validation_json": row[0]}
        reason = "Its saved check results could not be read. Check this file again before replacing it."
    previous = object_dict(validation.get("automatic_publish"))
    delivery: dict[str, Any] = {"state": state, "reason": reason}
    if failure_attempts is None and previous.get("error") != "OperationalError":
        failure_attempts = previous.get("failure_attempts")
    if failure_attempts is not None:
        delivery["failure_attempts"] = failure_attempts
    if blockers is not None:
        delivery["blockers"] = blockers
    if error is not None:
        delivery["error"] = error
    changed_reason = {key: value for key, value in previous.items() if key != "retry_after"} != delivery
    now_epoch = time.time()
    if retry_after is None and (state in PUBLISH_ACTION_WAITS or state in {"waiting", REMAKING_AFTER_FAILED_CHECK}):
        delay = PUBLISH_RETRY_DELAY_SECONDS
        max_delay = MAX_PUBLISH_ACTION_RETRY_DELAY_SECONDS if state in PUBLISH_ACTION_WAITS else MAX_PUBLISH_RETRY_DELAY_SECONDS
        if not changed_reason and isinstance(previous.get("retry_after"), (float, int)):
            try:
                last_delay = previous["retry_after"] - datetime.fromisoformat(row.updated_at).timestamp()
                delay = min(max(delay, last_delay * 2), max_delay)
            except (TypeError, ValueError):
                LOGGER.warning("Could not read the last publishing wait time for item %s", item_id)
        retry_after = now_epoch + delay
    if retry_after is not None:
        delivery["retry_after"] = retry_after
    if validation.get("automatic_publish") == delivery:
        connection.rollback()
        return
    validation["automatic_publish"] = delivery
    now = datetime.fromtimestamp(now_epoch, UTC).isoformat()
    connection.execute(
        update(staged_artifacts)
        .where(staged_artifacts.c.library_item_id == item_id)
        .values(validation_json=json.dumps(validation), updated_at=now)
    )
    if changed_reason:
        connection.execute(
            insert(item_events).values(
                library_item_id=item_id,
                event_type="automatic_publish_waiting",
                details_json=json.dumps(delivery),
                created_at=now,
            )
        )
    connection.commit()
