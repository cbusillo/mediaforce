import json
import os
import re
import shlex
import socket
import subprocess
import threading
import time
import fcntl
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import delete
from sqlalchemy import func
from sqlalchemy import literal_column
from sqlalchemy import select
from sqlalchemy import update
from sqlalchemy import and_, or_
from sqlalchemy.exc import OperationalError
from sqlalchemy.sql.elements import ColumnElement
from fastapi import HTTPException

from mediaforce.core.media_storage import probe_media_path, stalled_media_read
from mediaforce.core.config import MediaforceConfig
from mediaforce.web.runtime.scratch_reservations import calibration_scratch_reservations
from mediaforce.ops.runtime_install import UNKNOWN_FINISH_ALLOWANCE_SECONDS, read_update_intent
from mediaforce.web.runtime.controller_storage_recovery import controller_storage_admission, controller_storage_admission_issue
from mediaforce.hosts.config import configured_remote_host_execution_mode, ssh_target_for_host
from mediaforce.hosts.mount_runtime import finder_mount_roots_for_paths
from mediaforce.hosts.transport import SSH_ACCESS_REFUSED_MARKERS, EncodeConnectionLostError, ssh_host_unreachable
from mediaforce.core.db import DBClient, DBRow, is_database_busy_failure, open_db
from mediaforce.core.db_tables import encode_jobs
from mediaforce.core.db_tables import calibration_jobs
from mediaforce.core.db_tables import item_events
from mediaforce.core.db_tables import library_items
from mediaforce.core.db_tables import staged_artifacts
from mediaforce.core.evidence import stable_json_hash, stable_policy_hash, stable_source_id
from mediaforce.library.season_redo import backup_encode_host
from mediaforce.core.db_tables import season_redos
from mediaforce.encoding.encode_queue import untried_size_search_computer, ACTIVE_ENCODE_JOB_STATUSES, RUNNABLE_ENCODE_JOB_KINDS, remove_kept_encode_files, ensure_queue_state, \
    EncodeRunFile, encode_run_manifest_files, encode_run_manifest_indexes, list_child_encode_jobs, load_encode_job, load_queue_state, persisted_encode_host_payload, save_encode_job, save_queue_state, size_answer_keeps_original
from mediaforce.core.process_control import (
    ManagedProcessController,
    ProcessCancelledError,
    ProcessDeadlineEnforcementError,
    ScheduleWindowClosedError,
    StartOverCancelledError,
)
from mediaforce.core.schedule_deadline import SCHEDULE_CLOSE_DEADLINE_KEY, parse_schedule_close_deadline
from mediaforce.core.type_defs import float_value, int_value, object_dict, object_list
from mediaforce.encoding.duration_estimate import EncodeDurationEstimate, EncodeDurationSample, \
    estimate_encode_job_duration, estimate_fits_before_schedule_close, load_encode_duration_samples, running_encode_finish
from mediaforce.encoding.free_space import CapacityCache
from mediaforce.encoding.quality import CONTAINMENT_UNPROVEN_FAILURE_KIND, CONTAINMENT_UNPROVEN_OWNER_STEP, \
    REMOTE_QUALITY_TIMEOUT_FAILURE_KIND, QualityTempSetupError, RemoteQualityTimeoutError, \
    analyze_quality_policy_failure, quality_error_message, stop_timed_out_remote_quality_run
from mediaforce.encoding.staged_host import SCRATCH_DIR_PREFIX, STAGED_JOB_KEY, StagedScratchError, host_scratch_root, measure_scratch_free_bytes, \
    required_scratch_bytes
from mediaforce.hosts.types import is_stop_signal_exit, is_storage_io_failure, is_vmaf_model_load_failure
from mediaforce.encoding.cadence import CadenceResolutionError
from mediaforce.encoding.free_space import ReserveInputError
from mediaforce.encoding.staging import FinishedOutputNotVisibleError, \
    StagedOutputHeldForReviewError, UnreadableEncodeOutputError, partial_output_path, safe_unlink
from mediaforce.encoding.remote_cleanup import RemoteHostUnreachableError, confirm_computer_runs_no_quality_run, \
    end_remote_output_writers
from mediaforce.encoding.dispatch_coordination import STANDALONE_CLI_ENCODE_ORIGINS, locked_encode_dispatch as _locked_encode_dispatch
from mediaforce.encoding.helpers import resolve_item_staging_path
from mediaforce.encoding.plain_failure import FINAL_SIZE_MISS_RE, QUALITY_FLOOR_CONFLICT_RE, no_reachable_quality_setting, \
    QUALITY_SAFE_BRACKET_MISS_RE, final_size_miss_sentence
from mediaforce.encoding.streams import StreamPlanIdentityError
from mediaforce.tuning.av1_cold_start import AV1ColdStartContractError
from mediaforce.tuning.content_intent_observations import ContentIntentObservationConflictError
from mediaforce.tuning.quality_observations import QualityObservationConflictError
from mediaforce.tuning.target_size_search import NO_QUALITY_SAFE_CANDIDATE, QUALITY_SAFE_BRACKET_MISS_REASON, FinalSizeMissError, \
    TargetSizeSearchError
from mediaforce.tuning.compression_intent import (
    CompressionEvidenceKind,
    CompressionEvidenceRef,
    authorize_compression_change,
    compression_intent_from_item,
)
from mediaforce.tuning.size_goals import SizeGoalIntent, size_goal_from_policy
from mediaforce.tuning.stream_budget import StreamBudgetIdentityError, StreamBudgetInfeasibleError, \
    item_output_size_goal, resolve_stream_budget_ledger
from mediaforce.remote import HostReadinessError, execution_mode_for_host, host_media_access_for_host, run_remote_command
from mediaforce.web.runtime.encode_scheduler import COMPUTER_WORK_WINDOW_WAITING_REASON, HOST_WINDOW_IMPOSSIBLE_MARKER, \
    HOST_WINDOW_TOO_SHORT_REASON, SCHEDULE_CLOSE_WAITING_REASON
from mediaforce.web.runtime.host_runtime import host_config_for_key, host_lifecycle_start_command
from mediaforce.library.motion_keep_state import any_keep_decision
from mediaforce.core.utils import timestamp
from mediaforce.web.runtime.worker_supervision import run_supervised_worker_loop


class _EncodeRetryArtifactCleanupOutcome(StrEnum):
    CLEANED = "cleaned"
    CLEANUP_DEFERRED = "cleanup_deferred"
    CLEANUP_FAILED = "cleanup_failed"
    MANIFEST_UNREADABLE = "manifest_unreadable"


class _StagingPathCleanupOutcome(StrEnum):
    CLEANED = "cleaned"
    CLEANUP_DEFERRED = "cleanup_deferred"
    CLEANUP_FAILED = "cleanup_failed"


@dataclass(frozen=True, slots=True)
class _StagingPathCleanupResult:
    outcome: _StagingPathCleanupOutcome
    detail: str | None = None
    # The computer that holds the file did not answer, for example because it is asleep.
    host_unreachable: bool = False
    # The computer answered, but refused the sign-in or could not confirm the file is free.
    check_failed: bool = False


@dataclass(frozen=True, slots=True)
class _EncodeRetryArtifactCleanupResult:
    outcome: _EncodeRetryArtifactCleanupOutcome
    detail: str | None = None
    # Deferred only because the computer that made the unfinished file did not answer.
    waiting_for_computer: bool = False
    # Deferred because that computer answered but its check did not get through; waiting will not fix it.
    check_failed: bool = False


class _CleanupOwnershipDeferral(RuntimeError):
    """Mediaforce's own records say the file is in use again; the computer itself was not at fault."""


class EncodeRetryWaitsForComputerError(HTTPException):
    """An owner's retry is refused only because the computer that made the unfinished file did not answer.

    A caller that can keep the retry pending lets the queue finish it once that computer is back.
    """

    def __init__(self, host: Mapping[str, Any]) -> None:
        self.host = dict(host)
        super().__init__(status_code=409, detail=encode_retry_refused_for_computer_message(self.host))


# Progress key naming the computer a retry waits for, so the season lists that wait by computer.
WAITING_FOR_COMPUTER_PROGRESS_KEY = "waiting_for_computer"
# Progress key marking an owner's retry the queue finishes once its computer is back. It outlives
# temporary waits and goes only when cleanup gets through or the retry asks the owner.
PENDING_OWNER_RETRY_PROGRESS_KEY = "pending_owner_retry"
RETRY_CLEANUP_RECEIPT_PROGRESS_KEY = "retry_cleanup_receipt"


def _computer_label(host: Mapping[str, Any]) -> str:
    return str(host.get("label") or host.get("key") or host.get("host") or "").strip() or "the computer that made it"


def encode_retry_waiting_for_computer_reason(host: Mapping[str, Any]) -> str:
    """Why a retried episode waits: its earlier computer must answer before its unfinished file is removed."""
    label = _computer_label(host)
    return (
        f"Waiting for {label} to be available, such as in its next work window, to remove the unfinished "
        f"file it left. It is made again then, with no need to retry it."
    )


def owner_retry_waiting_for_computer_fields(host: Mapping[str, Any], *, now_iso: str) -> dict[str, Any]:
    """A retried episode's queue fields while it waits for the computer holding its unfinished file.

    The queue's retry pass removes that file once the computer answers, waking it only inside its
    work window, and only then queues the episode.
    """
    return {
        "status": "retry_backoff",
        "host": dict(host),
        "retry_not_before": now_iso,
        "waiting_reason": encode_retry_waiting_for_computer_reason(host),
        "progress": {WAITING_FOR_COMPUTER_PROGRESS_KEY: _computer_label(host), PENDING_OWNER_RETRY_PROGRESS_KEY: True},
    }


def _pending_retry_check_failed_message(host: Mapping[str, Any], detail: str | None) -> str:
    """Why a retry that waited for its computer now needs the owner: the computer answered but the check failed."""
    label = _computer_label(host)
    if any(marker in (detail or "").lower() for marker in SSH_ACCESS_REFUSED_MARKERS):
        lead = (
            f"{label} is back but refused Mediaforce's sign-in, so the unfinished file it left could not be "
            f"checked. Fix the sign-in on {label}, then retry this episode."
        )
    else:
        lead = (
            f"{label} is back but Mediaforce could not confirm its earlier encode ended, so the unfinished "
            f"file it left was kept. Check {label}, then retry this episode."
        )
    return f"{lead} Details: {detail}" if detail else lead


def _deferred_cleanup_result(
        results: list[_StagingPathCleanupResult], host: Mapping[str, Any], deps: "EncodeQueueRuntimeDeps",
        *, fallback_detail: str | None = None,
) -> _EncodeRetryArtifactCleanupResult:
    """One deferred result for these file checks: waiting only when the computer did not answer at all."""
    reasons = "; ".join(result.detail for result in results if result.detail)
    if results and all(result.host_unreachable for result in results):
        # The owner reads which computer it waits for; the SSH text is for diagnosis.
        deps.logger.info("Retry cleanup is waiting for its computer to answer: %s", reasons)
        return _EncodeRetryArtifactCleanupResult(
            _EncodeRetryArtifactCleanupOutcome.CLEANUP_DEFERRED,
            detail=encode_retry_waiting_for_computer_reason(host),
            waiting_for_computer=True,
        )
    detail = reasons or None
    if fallback_detail is not None:
        detail = fallback_detail + (f" Details: {reasons}" if reasons else "")
    return _EncodeRetryArtifactCleanupResult(
        _EncodeRetryArtifactCleanupOutcome.CLEANUP_DEFERRED,
        detail=detail,
        check_failed=any(result.check_failed for result in results),
    )


def encode_retry_refused_for_computer_message(host: Mapping[str, Any]) -> str:
    label = _computer_label(host)
    return (
        f"Waiting for {label} to be available, such as in its next work window, to remove the unfinished "
        f"file it left. Retry this episode once {label} is available."
    )


@dataclass(slots=True)
class EncodeQueueRuntimeDeps:
    load_config: Any
    now_iso: Any
    parse_iso: Any
    host_runtime_rows: Any
    schedule_profile_policy_for_host: Any
    scheduler_allows_encode_run: Any
    max_encode_schedule_window_seconds: Any
    host_lifecycle_start_command: Any
    ensure_encode_host_ready: Any
    stop_encode_host_if_configured: Any
    encode_manifest_items: Any
    dispatch_encode_job: Any
    active_encode_process_controllers: Any
    encode_reserve_preflight: Any
    logger: Any
    encode_queue_poll_seconds: float
    encode_job_lease_seconds: int
    encode_job_heartbeat_seconds: float
    encode_job_progress_write_interval_seconds: float
    encode_job_retry_base_delay_seconds: int
    encode_job_retry_max_delay_seconds: int
    encode_job_max_attempts: int
    encode_host_cooldown_seconds: int
    live_encode_job_controller: Callable[[str], ManagedProcessController | None] | None = None
    scratch_admission_history: dict[str, "_ScratchAdmissionSnapshot"] = field(default_factory=dict)
    scratch_capacity_samples: dict[str, "_ScratchAdmissionSnapshot"] = field(default_factory=dict)
    scratch_ready_hosts: dict[str, dict[str, Any]] = field(default_factory=dict)
    scratch_admission_tasks: dict[str, threading.Thread] = field(default_factory=dict)
    scratch_admission_task_hosts: dict[str, dict[str, Any]] = field(default_factory=dict)
    scratch_admission_lock: threading.Lock = field(default_factory=threading.Lock)
    scratch_admission_pass_started: float = 0


@dataclass(frozen=True, slots=True)
class _ScratchAdmissionSnapshot:
    free_bytes: int | None
    retry_after_monotonic: float
    measured_at_monotonic: float = 0


ENCODE_HOST_BACKUP_FAILURE_THRESHOLD = 2
SCHEDULE_CLOSE_ERROR_MESSAGE = "Encode host schedule window closed."
UNKNOWN_ENCODE_FAILURE_MESSAGE = (
    "The encode stopped with an error Mediaforce does not recognise. It will be tried again."
)
UNKNOWN_ENCODE_FAILURE_EXHAUSTED_MESSAGE = (
    "The encode kept stopping with an error Mediaforce does not recognise, so it needs you. "
    "The error details are saved with this job."
)
UNKNOWN_FAILURE_DETAIL_MAX_CHARS = 4000
# The encode host finished the file but this machine cannot see it on the shared storage (#906).
OUTPUT_NOT_VISIBLE_FAILURE_KIND = "output_not_visible"
REMOTE_QUALITY_TIMEOUT_RETRY_NOTE = "It will be tried again."
REMOTE_QUALITY_TIMEOUT_EXHAUSTED_NOTE = "It kept running too long, so this file needs you."
QUALITY_RUN_RECHECK_NOTE = "Mediaforce will check that computer again and try this file once that run has ended."
QUALITY_CONTAINMENT_PROGRESS_KEY = "quality_containment"
UNCONFIRMED_RUN_ASK_AFTER = timedelta(hours=24)
SCOPED_QUALITY_TEMP_DIR_NAME = re.compile(r"\.mediaforce-ab-av1-[0-9a-f]{32}")
SCRATCH_WORK_DIR_NAME = re.compile(re.escape(SCRATCH_DIR_PREFIX) + r"[0-9a-f]{32}")
# Failures a retry cannot change: a measured result, a plan or evidence contract, or a finished
# output kept for review (a retry's cleanup would delete it).
CERTAIN_ENCODE_FAILURES: tuple[type[Exception], ...] = (
    AV1ColdStartContractError,
    CadenceResolutionError,
    ContentIntentObservationConflictError,
    FinalSizeMissError,
    QualityObservationConflictError,
    ReserveInputError,
    StagedOutputHeldForReviewError,
    StreamBudgetIdentityError,
    StreamBudgetInfeasibleError,
    StreamPlanIdentityError,
    TargetSizeSearchError,
)
LIBRARY_NOT_COMPRESSING_WAITING_REASON = "This library is set to View only or Off in Settings."
NEW_SIZE_GOAL_NEXT_STEP = "Choose a new size goal and make a new sample before trying again."
SIZE_QUESTION_QUALITY_NEEDS_MORE = "quality_needs_more"
SIZE_QUESTION_NO_SETTING_FITS = "no_setting_fits"
# A measured quality-floor conflict may raise one item's size goal this far without an operator.
QUALITY_FLOOR_EXCEPTION_MAX_GROWTH = 1.5


def recover_encode_queue(
        connection: DBClient,
        config: MediaforceConfig,
        deps: EncodeQueueRuntimeDeps,
) -> None:
    connection.commit()
    reconcile_encode_jobs(connection, config, deps, restart_recovery=True)
    sweep_stopped_remote_encodes(connection, config, deps)
    _release_jobs_stranded_by_an_outage(connection, deps)
    _check_held_quality_runs_again(connection, config, deps)
    clear_stale_encoding_items_when_idle(connection, config, deps)
    connection.commit()


def _active_encode_outputs(
        connection: DBClient, config: MediaforceConfig | None, *, exclude_job_id: str | None = None,
        statuses: tuple[str, ...] = ("running",),
) -> tuple[set[int], set[str]] | None:
    query = select(encode_jobs.c.job_id, encode_jobs.c.status, encode_jobs.c.manifest_path,
                   encode_jobs.c.manifest_indexes_json, encode_jobs.c.host_json).where(
        encode_jobs.c.status.in_(statuses), encode_jobs.c.job_kind.in_(
            (*RUNNABLE_ENCODE_JOB_KINDS, "folder") if "queued" in statuses else RUNNABLE_ENCODE_JOB_KINDS))
    if exclude_job_id:
        query = query.where(encode_jobs.c.job_id != exclude_job_id)
    active_items: set[int] = set()
    active_paths: set[str] = set()
    for row in connection.execute(query).mappings().all():
        try:
            manifest = json.loads(Path(row["manifest_path"]).read_text(encoding="utf-8"))
            indexes = json.loads(row["manifest_indexes_json"] or "null")
            items = object_list(manifest.get("items"))
            if not items:
                return None
            selected = indexes if isinstance(indexes, list) else range(len(items))
            active_host = object_dict(json.loads(row["host_json"] or "{}"))
            for index in selected:
                item = object_dict(items[index])
                if item.get("library_item_id") is not None:
                    active_items.add(int(item["library_item_id"]))
                if row["status"] != "running":
                    if item.get("library_item_id") is None:
                        return None
                    continue
                recorded_path = str(item.get("staging_path") or "").strip()
                if recorded_path:
                    active_paths.update((recorded_path, str(partial_output_path(Path(recorded_path)))))
                path = (
                    str(resolve_item_staging_path(config, item, host=active_host,
                                                  host_media_access_for_host=host_media_access_for_host))
                    if config is not None else str(item.get("staging_path") or "")
                )
                if not path:
                    return None
                active_paths.update((path, str(partial_output_path(Path(path)))))
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            return None
    return active_items, active_paths


def sweep_stopped_remote_encodes(connection: DBClient, config: MediaforceConfig, deps: EncodeQueueRuntimeDeps) -> None:
    connection.commit()
    try:
        with _locked_encode_dispatch(connection):
            _sweep_stopped_remote_encodes(connection, config, deps)
    except BlockingIOError:
        return


def retained_encode_writer_filter() -> ColumnElement[bool]:
    return and_(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS), or_(
        encode_jobs.c.status == "stopped",
        and_(encode_jobs.c.status == "needs_attention", encode_jobs.c.last_failure_kind.in_(("worker_restart", "stale_lease"))),
    ))


def encode_writer_cleanup_pending(config: MediaforceConfig | None, job: dict[str, Any]) -> bool:
    if (job.get("terminal_reason") == KEPT_ORIGINAL_TERMINAL_REASON
            and int_value(job.get("attempt_count")) == 0 and job.get("started_at") is None):
        return False
    host = object_dict(job.get("host"))
    if execution_mode_for_host(host) != "ssh":
        return True
    if host_media_access_for_host(host) == "stream":
        return not (job.get("terminal_reason") == CONTROLLER_RESTART_STOP_REASON or job.get("last_failure_kind") == "worker_restart")
    if config is None:
        return True
    try:
        items = _encode_job_estimate_items(job, manifest_items_cache={}, strict_indexes=True)
        receipt = _remote_cleanup_receipt(config, job, items)
    except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError):
        return True
    return object_dict(job.get("progress")).get("remote_cleanup_verified") != receipt


def _remote_cleanup_receipt(
        config: MediaforceConfig, job: Mapping[str, Any], items: list[dict[str, Any]], *, quality_scope: str | None = None,
) -> str:
    if not items:
        raise ValueError("The earlier attempt's saved file selection is unavailable.")
    host = object_dict(job.get("host"))
    payload = {
        "job_id": job["job_id"], "started_at": job.get("started_at"),
        "attempt_count": job.get("attempt_count"), "host": host,
        "outputs": [str(resolve_item_staging_path(
            config, item, host=host, host_media_access_for_host=host_media_access_for_host,
        )) for item in items],
    }
    if quality_scope is not None:
        payload["quality_scope"] = quality_scope
    return stable_json_hash(payload)


def _quality_containment_scope(config: MediaforceConfig, job: Mapping[str, Any], items: list[dict[str, Any]]) -> str:
    """The unconfirmed run's own work folder, once it still matches this attempt, computer and outputs."""
    host = object_dict(job.get("host"))
    context = object_dict(object_dict(job.get("progress")).get(QUALITY_CONTAINMENT_PROGRESS_KEY))
    scope = str(context.get("scoped_temp_dir") or "")
    if execution_mode_for_host(host) != "ssh":
        raise RuntimeError("This run needs a separate recovery check on the computer where it started.")
    if not scope:
        raise RuntimeError("Mediaforce did not save which work folder that run used, so its stop cannot be confirmed.")
    if (not job.get("started_at") or int_value(job.get("attempt_count")) < 1
            or context.get("host_key") != _recorded_host_key(host)
            or not _is_its_own_work_folder(config, host, scope)
            or context.get("receipt") != _remote_cleanup_receipt(config, job, items, quality_scope=scope)):
        raise RuntimeError("The saved quality run does not match this attempt, computer and work folder.")
    return scope


def _is_its_own_work_folder(config: MediaforceConfig, host: dict[str, Any], scope: str) -> bool:
    folder = PurePosixPath(scope)
    if host_media_access_for_host(host) == "mounted" and SCOPED_QUALITY_TEMP_DIR_NAME.fullmatch(folder.name):
        return Path(scope).parent == config.staging_root_for_host(host)
    scratch_root = host_scratch_root(host)
    return (scratch_root is not None and SCRATCH_WORK_DIR_NAME.fullmatch(folder.name) is not None
            and folder.parent == scratch_root)


def _recorded_host_key(host: Mapping[str, Any]) -> str:
    return str(host.get("key") or host.get("host") or "").strip()


def _unconfirmed_run_computer(config: MediaforceConfig, job: Mapping[str, Any]) -> dict[str, Any]:
    host = object_dict(job.get("host"))
    if (execution_mode_for_host(host) != "ssh" or host_media_access_for_host(host) != "mounted"
            or host.get(STAGED_JOB_KEY)):
        raise RuntimeError("This run needs a separate recovery check on the computer where it started.")
    ran_on = object_dict(job.get("last_host"))
    key, endpoint = str(ran_on.get("key") or "").strip(), str(ran_on.get("host") or "").strip()
    context = object_dict(object_dict(job.get("progress")).get(QUALITY_CONTAINMENT_PROGRESS_KEY))
    configured = [entry for entry in config.remote_hosts if ssh_target_for_host(object_dict(entry)) == endpoint]
    if (not endpoint or key != endpoint or not job.get("started_at") or len(configured) != 1
            or configured_remote_host_execution_mode(object_dict(configured[0])) != "ssh"
            or _recorded_host_key(host) != key or ssh_target_for_host(host) != endpoint
            or context.get("host_key") not in (None, key) or context.get("endpoint") not in (None, endpoint)):
        raise RuntimeError("Mediaforce's record of which computer ran it is missing or does not match.")
    return host


def _show_quality_run_ended(config: MediaforceConfig, job: Mapping[str, Any], items: list[dict[str, Any]]) -> None:
    context = object_dict(object_dict(job.get("progress")).get(QUALITY_CONTAINMENT_PROGRESS_KEY))
    if context.get("scoped_temp_dir"):
        stop_timed_out_remote_quality_run(
            object_dict(job.get("host")), _quality_containment_scope(config, job, items), wake_before_connect=False,
        )
        return
    confirm_computer_runs_no_quality_run(_unconfirmed_run_computer(config, job), run_command=run_remote_command)


def _waits_for_quality_run_stop(job: Mapping[str, Any]) -> bool:
    return (job.get("status") == "retry_backoff"
            and job.get("last_failure_kind") == CONTAINMENT_UNPROVEN_FAILURE_KIND
            and bool(object_dict(object_dict(job.get("progress")).get(QUALITY_CONTAINMENT_PROGRESS_KEY))))


def _confirm_quality_run_stopped(
        connection: DBClient, config: MediaforceConfig | None, job: dict[str, Any],
        manifest_items: list[dict[str, Any]], deps: EncodeQueueRuntimeDeps,
) -> _EncodeRetryArtifactCleanupResult | None:
    """None once the waiting job's own timed-out quality run is confirmed ended and the job is unchanged."""
    host = object_dict(job.get("host"))
    manifest_path = Path(str(job.get("manifest_path") or "").strip())
    unconfirmed: _EncodeRetryArtifactCleanupResult | None = None
    try:
        if config is None:
            raise RuntimeError("Mediaforce's settings were unavailable, so the quality run could not be checked.")
        items = _encode_job_estimate_items(job, manifest_items_cache={manifest_path: manifest_items}, strict_indexes=True)
        _show_quality_run_ended(config, job, items)
    except RemoteHostUnreachableError as exc:
        unconfirmed = _deferred_cleanup_result(
            [_StagingPathCleanupResult(_StagingPathCleanupOutcome.CLEANUP_DEFERRED, detail=str(exc), host_unreachable=True)],
            host, deps,
        )
    except Exception as exc:
        unconfirmed = _EncodeRetryArtifactCleanupResult(
            _EncodeRetryArtifactCleanupOutcome.CLEANUP_DEFERRED, detail=str(exc)[-2000:], check_failed=True,
        )
    connection.commit()
    current = load_encode_job(connection, str(job["job_id"]))
    if current is None or stable_json_hash(current) != stable_json_hash(job):
        return _EncodeRetryArtifactCleanupResult(
            _EncodeRetryArtifactCleanupOutcome.CLEANUP_DEFERRED,
            detail="The queue attempt changed; refresh the file before retrying.",
        )
    if unconfirmed is None:
        deps.logger.info("Quality run for %s is confirmed ended on its computer.", job["job_id"])
    return unconfirmed


def _sweep_stopped_remote_encodes(connection: DBClient, config: MediaforceConfig, deps: EncodeQueueRuntimeDeps) -> None:
    """Retained stopped jobs still identify outputs even after their artifact row is gone."""
    rows = connection.execute(
        select(encode_jobs.c.job_id)
        .where(retained_encode_writer_filter())
    ).mappings().all()
    active = _active_encode_outputs(connection, config)
    if active is None:
        # Unknown active ownership cannot safely be swept by output path.
        return
    _, active_paths = active
    failed_hosts: dict[str, str] = {}
    # Stop runs this sweep too: an episode a restart had stopped then stays stopped for the owner.
    owner_stop_requested = bool(load_queue_state(connection).get("stop_requested"))
    for row in rows:
        job = load_encode_job(connection, str(row["job_id"]))
        if job is None:
            continue
        restart_stop = job["status"] == "stopped" and job.get("terminal_reason") == CONTROLLER_RESTART_STOP_REASON
        if restart_stop and owner_stop_requested:
            snapshot = stable_json_hash(job)
            job["terminal_reason"] = None
            reloaded = load_encode_job(connection, str(row["job_id"])) if _save_swept_job(
                connection, job, snapshot, deps) else None
            if reloaded is None:
                continue
            job, restart_stop = reloaded, False
        snapshot = stable_json_hash(job)
        host = object_dict(job.get("host"))
        host_key = str(host.get("host") or host.get("key") or stable_json_hash(host))
        progress = object_dict(job.get("progress"))
        if execution_mode_for_host(host) != "ssh" or host_media_access_for_host(host) == "stream":
            if not restart_stop:
                continue
            _settle_restart_stop_without_remote_writer(connection, job, snapshot, deps)
            continue
        selected_items: list[Any] = []
        try:
            items = object_list(json.loads(Path(job["manifest_path"]).read_text(encoding="utf-8")).get("items"))
            indexes = encode_run_manifest_indexes(job, len(items), strict_indexes=True)
            selected_items = [items[index] for index in indexes]
            receipt = _remote_cleanup_receipt(config, job, [object_dict(item) for item in selected_items])
            if progress.get("remote_cleanup_verified") == receipt:
                continue
            connection.commit()
            with _locked_manifest_cleanup(Path(job["manifest_path"])):
                changed_during_cleanup = False
                for index in indexes:
                    path = str(resolve_item_staging_path(
                        config, object_dict(items[index]), host=host, host_media_access_for_host=host_media_access_for_host,
                    ))
                    item_id = object_dict(items[index]).get("library_item_id")
                    if (not path or path in active_paths or (
                            item_id is not None and _active_standalone_cli_encode(connection, int(item_id)))):
                        raise RuntimeError("An active encode owns this file or its output path is unknown.")
                    for target in (Path(path), partial_output_path(Path(path))):
                        connection.commit()
                        current = load_encode_job(connection, str(job["job_id"]))
                        if current is None or stable_json_hash(current) != snapshot:
                            changed_during_cleanup = True
                            break
                        if host_key in failed_hosts:
                            raise RuntimeError(failed_hosts[host_key])
                        try:
                            end_remote_output_writers(
                                host, target, run_command=run_remote_command,
                                ownership_check=(lambda: _assert_cleanup_ownership(connection, int(item_id)))
                                if item_id is not None else None,
                            )
                        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                            failed_hosts[host_key] = str(exc)
                            raise
                    if changed_during_cleanup:
                        break
                if changed_during_cleanup:
                    connection.rollback()
                    continue
        except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError, subprocess.SubprocessError) as exc:
            message = f"Waiting to stop the earlier attempt on its computer before making this file again. {exc}"
            if restart_stop:
                # Ask once and wait: an encode that may still be writing is never started again blindly.
                episode, host_label = _restart_stop_names(job, selected_items)
                job["error"] = _restart_stop_unconfirmed_message(episode, host_label)
                progress["restart_cleanup_detail"] = str(exc)[:2000]
                job["progress"] = progress
            elif job["status"] == "stopped":
                job["error"] = f"{STOPPED_CLEANUP_PENDING_MESSAGE} {exc}"
            else:
                job["waiting_reason"] = message
        else:
            progress["remote_cleanup_verified"] = receipt
            progress.pop("restart_cleanup_detail", None)
            job["progress"] = progress
            if restart_stop:
                if int_value(job.get("attempt_count")) < deps.encode_job_max_attempts:
                    _requeue_restart_stopped_job(job, deps)
                else:
                    job["error"] = _restart_stop_last_attempt_message(_restart_stop_names(job, selected_items)[0])
                    progress["restart_stop_last_attempt"] = True
            elif job["status"] == "stopped":
                job["error"] = "Encode queue job was stopped; its remote processes have ended."
            else:
                job["waiting_reason"] = None
        connection.commit()
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        current = load_encode_job(connection, str(job["job_id"]))
        if current is None or stable_json_hash(current) != snapshot:
            connection.rollback()
            continue
        job["updated_at"] = deps.now_iso()
        save_encode_job(connection, job)
        sync_encode_job_parent(connection, job, deps)
        connection.commit()


def _settle_restart_stop_without_remote_writer(
        connection: DBClient, job: dict[str, Any], snapshot: str, deps: EncodeQueueRuntimeDeps,
) -> None:
    """Requeue or ask about a restart-stopped child whose output no remote encoder wrote.

    A streamed encode's output is written by the Mediaforce process that shut down, so that writer
    has ended. A local encoder was that process's own child, which a new process cannot confirm ended.
    """
    episode, host_label = _restart_stop_names(job)
    if execution_mode_for_host(object_dict(job.get("host"))) == "ssh":
        if int_value(job.get("attempt_count")) < deps.encode_job_max_attempts:
            _requeue_restart_stopped_job(job, deps)
        else:
            job["error"] = _restart_stop_last_attempt_message(episode)
            job["progress"] = {**object_dict(job.get("progress")), "restart_stop_last_attempt": True}
    else:
        job["error"] = _restart_stop_unconfirmed_message(episode, host_label)
    _save_swept_job(connection, job, snapshot, deps)


def _save_swept_job(
        connection: DBClient, job: dict[str, Any], snapshot: str, deps: EncodeQueueRuntimeDeps,
) -> bool:
    """Save a sweep's change unless the job changed meanwhile; True when the job now holds `job`."""
    connection.commit()
    connection.exec_driver_sql("BEGIN IMMEDIATE")
    current = load_encode_job(connection, str(job["job_id"]))
    if current is None or stable_json_hash(current) != snapshot:
        connection.rollback()
        return False
    if current == job:
        connection.rollback()
        return True
    job["updated_at"] = deps.now_iso()
    save_encode_job(connection, job)
    sync_encode_job_parent(connection, job, deps)
    connection.commit()
    return True


def reconcile_encode_jobs(
        connection: DBClient,
        config: MediaforceConfig,
        deps: EncodeQueueRuntimeDeps,
        *,
        restart_recovery: bool = False,
) -> None:
    now = datetime.now(tz=UTC)
    _release_stopped_holds_whose_run_ended(connection, config, deps, now)
    running_rows = connection.execute(
        select(encode_jobs.c.job_id)
        .where(encode_jobs.c.status == "running")
        .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
    ).mappings().fetchall()
    for row in running_rows:
        payload = load_encode_job(connection, str(row["job_id"]))
        if payload is None:
            continue
        lease_expires_at = deps.parse_iso(payload.get("lease_expires_at"))
        if not restart_recovery and lease_expires_at is not None and lease_expires_at > now:
            continue
        schedule_close_due = _encode_job_schedule_close_due(payload, now=now)
        if not restart_recovery and not schedule_close_due and _renew_lease_for_live_worker(
                connection, payload, deps, now=now,
        ):
            continue
        failure_kind = "worker_restart" if restart_recovery else "stale_lease"
        failure_message = (
            "Encode queue job was interrupted by a web process restart."
            if restart_recovery
            else STALE_LEASE_RECLAIM_MESSAGE
        )
        payload = _claim_stale_encode_job(
            connection,
            str(row["job_id"]),
            deps,
            restart_recovery=restart_recovery,
        )
        if payload is None:
            continue
        if schedule_close_due:
            transition_encode_job_schedule_close(connection, config, payload, deps)
            continue
        transition_encode_job_failure(
            connection,
            config,
            payload,
            deps,
            failure_kind=failure_kind,
            error_message=failure_message,
        )

    retry_backoff_rows = connection.execute(
        select(encode_jobs.c.job_id)
        .where(encode_jobs.c.status == "retry_backoff")
        .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
        .order_by(encode_jobs.c.created_at, literal_column("rowid"))
    ).mappings().fetchall()
    retry_wake_errors: dict[tuple[str, str], str | None] = {}
    for row in retry_backoff_rows:
        payload = load_encode_job(connection, str(row["job_id"]))
        if payload is None:
            continue
        retry_not_before = deps.parse_iso(payload.get("retry_not_before"))
        if retry_not_before is not None and retry_not_before > now:
            continue
        snapshot = stable_json_hash(payload)
        retry_host = object_dict(payload.get("host"))
        state = load_queue_state(connection)
        wake_error: str | None = None
        if (not restart_recovery and not state.get("is_paused") and not state.get("stop_requested")
                and execution_mode_for_host(retry_host) == "ssh"
                and host_media_access_for_host(retry_host) != "stream"
                and deps.scheduler_allows_encode_run(
                    deps.schedule_profile_policy_for_host(config, retry_host),
                    bypass_schedule=bool(payload.get("bypass_schedule")), now=now, host_payload=retry_host,
                )):
            connection.commit()
            start_command = deps.host_lifecycle_start_command(retry_host)
            wake_key = (_encode_duration_host_cache_key(retry_host), start_command)
            try:
                if wake_key in retry_wake_errors:
                    wake_error = retry_wake_errors[wake_key]
                elif start_command:
                    started = deps.ensure_encode_host_ready(config, retry_host)
                    retry_wake_errors[wake_key] = None
                    if started:
                        # Use the existing preparation custody so the dispatched
                        # worker, or unused-preparation cleanup, owns shutdown.
                        with deps.scratch_admission_lock:
                            deps.scratch_ready_hosts[_scratch_capacity_key(retry_host)] = {
                                **retry_host, "scratch_admission_started": True,
                            }
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                wake_error = str(exc)
                retry_wake_errors[wake_key] = wake_error
        manifest_path = str(payload.get("manifest_path") or "").strip()
        if wake_error is not None:
            cleanup_outcome = _EncodeRetryArtifactCleanupResult(
                _EncodeRetryArtifactCleanupOutcome.CLEANUP_DEFERRED, detail=wake_error,
            )
        elif manifest_path:
            connection.commit()
            cleanup_outcome = _cleanup_encode_retry_artifacts(
                connection,
                manifest_path=Path(manifest_path),
                indexes=payload.get("manifest_indexes"),
                host=object_dict(payload.get("host")),
                expected_job=payload,
                deps=deps,
                config=config,
            )
        else:
            cleanup_outcome = _EncodeRetryArtifactCleanupResult(
                _EncodeRetryArtifactCleanupOutcome.MANIFEST_UNREADABLE,
            )
        waits_for_quality_run = _waits_for_quality_run_stop(payload)
        if waits_for_quality_run and (
                cleanup_outcome.outcome is _EncodeRetryArtifactCleanupOutcome.MANIFEST_UNREADABLE
                or (cleanup_outcome.outcome is _EncodeRetryArtifactCleanupOutcome.CLEANUP_DEFERRED
                    and _unconfirmed_run_waited_long_enough(payload, now, deps))):
            if _job_changed_since(connection, payload, snapshot):
                continue
            _ask_owner_about_unconfirmed_quality_run(
                connection, config, payload, deps, cleanup_outcome.detail or "Its saved file list could not be read.",
            )
            continue
        if cleanup_outcome.outcome is _EncodeRetryArtifactCleanupOutcome.MANIFEST_UNREADABLE:
            transition_encode_job_failure(
                connection,
                config,
                payload,
                deps,
                failure_kind="manifest_unreadable",
                error_message=(
                    "Encode retry manifest is missing, unreadable, or invalid. "
                    "Retry the item to create a fresh manifest."
                ),
            )
            continue
        pending_owner_retry = bool(object_dict(payload.get("progress")).get(PENDING_OWNER_RETRY_PROGRESS_KEY))
        if (cleanup_outcome.outcome is _EncodeRetryArtifactCleanupOutcome.CLEANUP_DEFERRED
                and cleanup_outcome.check_failed and pending_owner_retry):
            # The computer is back, but its check failed; waiting longer cannot fix that, so the owner hears why.
            progress = object_dict(payload.get("progress"))
            progress.pop(WAITING_FOR_COMPUTER_PROGRESS_KEY, None)
            progress.pop(PENDING_OWNER_RETRY_PROGRESS_KEY, None)
            payload["progress"] = progress
            transition_encode_job_failure(
                connection,
                config,
                payload,
                deps,
                failure_kind="deterministic",
                error_message=_pending_retry_check_failed_message(
                    object_dict(payload.get("host")), cleanup_outcome.detail,
                ),
            )
            continue
        if cleanup_outcome.outcome is _EncodeRetryArtifactCleanupOutcome.CLEANUP_DEFERRED:
            # The computer that holds the unfinished file cannot be reached. Each miss doubles the
            # wait, up to the retry cap, so an offline computer is not asked every minute forever.
            progress = object_dict(payload.get("progress"))
            deferrals = int_value(progress.get("cleanup_deferrals")) + 1
            progress["cleanup_deferrals"] = deferrals
            if cleanup_outcome.waiting_for_computer:
                progress[WAITING_FOR_COMPUTER_PROGRESS_KEY] = _computer_label(object_dict(payload.get("host")))
            else:
                progress.pop(WAITING_FOR_COMPUTER_PROGRESS_KEY, None)
            retry_delay = _encode_job_retry_delay_seconds(deferrals, deps)
            retry_not_before = (now + timedelta(seconds=retry_delay)).isoformat(timespec="seconds")
            host_label = str(object_dict(payload.get("host")).get("label") or "the computer that made it").strip()
            payload.update(
                {
                    "progress": progress,
                    "retry_not_before": retry_not_before,
                    "waiting_reason": (
                        cleanup_outcome.detail if cleanup_outcome.waiting_for_computer
                        else f"Waiting to confirm {host_label} finished its earlier run of this file; "
                        f"next check at {retry_not_before}" if waits_for_quality_run
                        else f"Waiting to reach {host_label} to remove an unfinished file it left; "
                        f"next try at {retry_not_before}"
                    ),
                }
            )
            _save_swept_job(connection, payload, snapshot, deps)
            continue
        if cleanup_outcome.outcome is _EncodeRetryArtifactCleanupOutcome.CLEANUP_FAILED:
            transition_encode_job_failure(
                connection,
                config,
                payload,
                deps,
                failure_kind="deterministic",
                error_message=_encode_retry_artifact_cleanup_error_message(
                    payload,
                    cleanup_outcome.detail,
                ),
            )
            continue
        progress = object_dict(payload.get("progress"))
        # The cleanup got through, so a later outage starts its backoff from the beginning.
        progress.pop("cleanup_deferrals", None)
        progress.pop(WAITING_FOR_COMPUTER_PROGRESS_KEY, None)
        progress.pop(PENDING_OWNER_RETRY_PROGRESS_KEY, None)
        progress.pop(QUALITY_CONTAINMENT_PROGRESS_KEY, None)
        progress[RETRY_CLEANUP_RECEIPT_PROGRESS_KEY] = {
            "host": str(retry_host.get("key") or retry_host.get("host") or ""), "cleaned_at": deps.now_iso(),
        }
        payload.update(
            {
                "status": "queued",
                "progress": progress,
                "retry_not_before": None,
                "waiting_reason": None,
                "updated_at": deps.now_iso(),
            }
        )
        if progress.get("progress_state") == "schedule_waiting":
            payload.update({"host": {}, "waiting_reason": SCHEDULE_CLOSE_WAITING_REASON})
        save_encode_job(connection, payload)
        sync_encode_job_parent(connection, payload, deps)

    state = load_queue_state(connection)
    running_count = running_encode_job_count(connection)
    if running_count == 0 and (state.get("active_job_id") or state.get("stop_requested")):
        state.update({"active_job_id": None, "stop_requested": False, "updated_at": deps.now_iso()})
        save_queue_state(connection, state)
    connection.commit()


def _job_changed_since(connection: DBClient, job: Mapping[str, Any], snapshot: str) -> bool:
    connection.commit()
    current = load_encode_job(connection, str(job["job_id"]))
    return current is None or stable_json_hash(current) != snapshot


def _unconfirmed_run_waited_long_enough(job: Mapping[str, Any], now: datetime, deps: EncodeQueueRuntimeDeps) -> bool:
    context = object_dict(object_dict(job.get("progress")).get(QUALITY_CONTAINMENT_PROGRESS_KEY))
    checking_since = deps.parse_iso(context.get("checking_since") or job.get("last_failure_at"))
    return checking_since is None or now - checking_since >= UNCONFIRMED_RUN_ASK_AFTER


def _ask_owner_about_unconfirmed_quality_run(
        connection: DBClient, config: MediaforceConfig, job: dict[str, Any], deps: EncodeQueueRuntimeDeps, detail: str,
) -> None:
    progress = object_dict(job.get("progress"))
    progress.pop(WAITING_FOR_COMPUTER_PROGRESS_KEY, None)
    progress.pop("cleanup_deferrals", None)
    context = object_dict(progress.get(QUALITY_CONTAINMENT_PROGRESS_KEY))
    progress[QUALITY_CONTAINMENT_PROGRESS_KEY] = {**context, "asked_at": deps.now_iso()}
    job["progress"] = progress
    original = str(context.get("timeout_message") or job.get("error") or "")
    transition_encode_job_failure(
        connection, config, job, deps, failure_kind=CONTAINMENT_UNPROVEN_FAILURE_KIND,
        error_message=f"{original} Details: {detail}",
    )


LIVE_WORKER_PROGRESS_GRACE = timedelta(minutes=10)
STALE_LEASE_RECLAIM_MESSAGE = "Encode queue job stopped heartbeating and was reclaimed for retry."


class ReclaimCancelledError(ProcessCancelledError):
    """The lease reclaim ended this worker; the job retries instead of stopping for the owner."""


class ControllerShutdownCancelledError(ProcessCancelledError):
    """Mediaforce itself is shutting down; the owner did not ask for this stop."""


# A child stopped only because Mediaforce shut down keeps this terminal reason until the next
# start confirms its earlier encode ended and queues it again. An owner's Stop never sets it.
CONTROLLER_RESTART_STOP_REASON = "controller_restart"
STORAGE_FAILURE_KINDS_NEEDING_EVIDENCE = frozenset({"storage_io", "controller_media_access"})
OUTAGE_STOP_KINDS = STORAGE_FAILURE_KINDS_NEEDING_EVIDENCE | {"controller_storage_unavailable", "host_configuration"}
OUTAGE_CHECKED_AT_STOP_KEY = "outage_checked_at_stop"
# An owner's Stop is final until the owner retries the episode, even while its cleanup is unfinished.
STOPPED_CLEANUP_PENDING_MESSAGE = (
    "Stopped. It stays stopped until you retry it; before it runs again, its earlier encode is ended "
    "and its unfinished file removed."
)
CONTROLLER_RESTART_REQUEUE_REASON = "Queued again after Mediaforce restarted; removing its unfinished file first."
STARTS_OVER_TERMINAL_REASON = "stopped_to_start_over"
STARTS_OVER_WAITING_REASON = "You stopped this file. It starts over when a computer is free."


def _restart_stop_names(job: Mapping[str, Any], items: list[Any] | None = None) -> tuple[str, str]:
    """The episode and the computer an owner-facing restart message names."""
    host_label = str(object_dict(job.get("host")).get("label") or "").strip() or "the computer that was encoding it"
    names = [
        Path(str(object_dict(item).get("rel_path") or "")).stem
        for item in (items or [])
        if str(object_dict(item).get("rel_path") or "").strip()
    ]
    if not names:
        current = str(object_dict(job.get("progress")).get("current_item_rel_path") or "").strip()
        names = [Path(current).stem] if current else []
    return (", ".join(names) or "this file"), host_label


def _restart_stop_unconfirmed_message(episode: str, host_label: str) -> str:
    return (
        f"Stopped when Mediaforce restarted. Mediaforce could not confirm that the earlier encode of "
        f"{episode} on {host_label} has ended, so it will not start it again by itself. "
        f"Check {host_label}, then retry this episode."
    )


def _restart_stop_last_attempt_message(episode: str) -> str:
    return (
        f"Stopped when Mediaforce restarted, during the last automatic attempt at {episode}. "
        f"Its earlier encode has ended; retry this episode to make it again."
    )


def _requeue_restart_stopped_job(job: dict[str, Any], deps: EncodeQueueRuntimeDeps) -> None:
    """Send a restart-stopped child back through retry cleanup, which removes its unfinished file first.

    The attempt it was on stays counted, so restarts during an episode still end at the attempt cap.
    """
    now_iso = deps.now_iso()
    job.update(
        {
            "status": "retry_backoff",
            "finished_at": None,
            "retry_not_before": now_iso,
            "waiting_reason": CONTROLLER_RESTART_REQUEUE_REASON,
            "terminal_reason": None,
            "last_failure_kind": "worker_restart",
            "last_failure_at": now_iso,
            "error": None,
        }
    )


def _start_over(job: dict[str, Any], deps: EncodeQueueRuntimeDeps) -> None:
    now_iso = deps.now_iso()
    job.update(
        {
            "status": "retry_backoff",
            "finished_at": None,
            "retry_not_before": now_iso,
            "waiting_reason": STARTS_OVER_WAITING_REASON,
            "terminal_reason": None,
            "last_failure_kind": None,
            "attempt_count": max(int_value(job.get("attempt_count")) - 1, 0),
            "error": None,
            "progress": _finalize_encode_job_progress(job, deps=deps, terminal_state="retry_backoff"),
        }
    )


def _renew_lease_for_live_worker(
        connection: DBClient,
        payload: dict[str, Any],
        deps: EncodeQueueRuntimeDeps,
        *,
        now: datetime,
) -> bool:
    """Keep a job whose worker still runs in this process; end a silent worker's encoder before the job is reclaimed."""
    job_id = str(payload.get("job_id") or "")
    live_controller = deps.live_encode_job_controller
    if live_controller is None:
        return False
    controller = live_controller(job_id)
    if controller is None:
        return False
    progress_at = deps.parse_iso(object_dict(payload.get("progress")).get("updated_at"))
    started_at = deps.parse_iso(payload.get("started_at"))
    # A heartbeat that landed late still proves the worker is alive; only a long silence ends it.
    heartbeat_at = deps.parse_iso(payload.get("heartbeat_at"))
    last_sign_of_life = max(
        (value for value in (progress_at, started_at, heartbeat_at) if value is not None),
        default=None,
    )
    if last_sign_of_life is None or now - last_sign_of_life > LIVE_WORKER_PROGRESS_GRACE:
        deps.logger.error(
            "Encode job %s lost its lease and its worker has been silent since %s; ending its encoder before reclaim.",
            job_id, last_sign_of_life,
        )
        controller.cancel(ReclaimCancelledError(STALE_LEASE_RECLAIM_MESSAGE))
        return False
    claimed = _claim_stale_encode_job(connection, job_id, deps, restart_recovery=False)
    if claimed is None:
        return True
    # Only the lease moves: heartbeat_at stays the worker's own evidence, so a renewal never counts
    # as a sign of life on the next check.
    claimed.update(
        {
            "lease_expires_at": _encode_job_lease_expires_at(deps),
            "updated_at": deps.now_iso(),
        }
    )
    save_encode_job(connection, claimed)
    connection.commit()
    deps.logger.warning(
        "Encode job %s missed its heartbeat but its worker is still running (last progress %s); lease renewed.",
        job_id, last_sign_of_life,
    )
    return True


def _claim_stale_encode_job(
        connection: DBClient,
        job_id: str,
        deps: EncodeQueueRuntimeDeps,
        *,
        restart_recovery: bool,
) -> dict[str, Any] | None:
    connection.commit()
    connection.exec_driver_sql("BEGIN IMMEDIATE")
    payload = load_encode_job(connection, job_id)
    if payload is None or str(payload.get("status") or "") != "running":
        connection.rollback()
        return None
    lease_expires_at = deps.parse_iso(payload.get("lease_expires_at"))
    if not restart_recovery and lease_expires_at is not None and lease_expires_at > datetime.now(tz=UTC):
        connection.rollback()
        return None
    return payload


def clear_stale_encoding_items_when_idle(
        connection: DBClient,
        config: MediaforceConfig,
        deps: EncodeQueueRuntimeDeps,
) -> int:
    connection.commit()
    try:
        with _locked_encode_dispatch(connection):
            return _clear_stale_encoding_items_when_idle(connection, config, deps)
    except BlockingIOError:
        return 0


def _clear_stale_encoding_items_when_idle(
        connection: DBClient, config: MediaforceConfig, deps: EncodeQueueRuntimeDeps,
) -> int:
    if running_encode_job_count(connection) > 0:
        return 0
    stale_rows = connection.execute(
        select(
            library_items.c.id,
            library_items.c.rel_path,
            library_items.c.status,
            staged_artifacts.c.staging_path,
            staged_artifacts.c.promoted_at,
            staged_artifacts.c.encode_completed_at,
            staged_artifacts.c.staging_fingerprint,
            staged_artifacts.c.encode_job_id,
            staged_artifacts.c.encode_host_key,
            staged_artifacts.c.encode_host_label,
            staged_artifacts.c.encode_host_mode,
            staged_artifacts.c.encode_media_access,
        )
        .select_from(
            library_items.outerjoin(
                staged_artifacts,
                staged_artifacts.c.library_item_id == library_items.c.id,
            )
        )
        .where(library_items.c.status == "encoding")
        .order_by(library_items.c.updated_at.asc(), library_items.c.id.asc())
    ).mappings().fetchall()
    if not stale_rows:
        return 0

    stale_ids: list[int] = []
    for row in stale_rows:
        item_id = int(row["id"])
        if _active_standalone_cli_encode(connection, item_id):
            continue
        encode_job_id = str(row["encode_job_id"] or "").strip()
        if encode_job_id:
            encode_job_status = connection.execute(
                select(encode_jobs.c.status).where(encode_jobs.c.job_id == encode_job_id)
            ).scalar_one_or_none()
            if str(encode_job_status or "") in {"queued", "retry_backoff", "running", "needs_attention"}:
                continue
        if row["promoted_at"] is not None or _staged_output_is_complete(row):
            if (
                    str(row["status"] or "") == "encoding"
                    and row["promoted_at"] is None
                    and str(row["staging_fingerprint"] or "").strip()
                    and str(row["encode_completed_at"] or "").strip()
            ):
                connection.execute(
                    update(library_items)
                    .where(library_items.c.id == row["id"])
                    .where(library_items.c.status == "encoding")
                    .values(status="encoded", updated_at=deps.now_iso())
                )
            continue
        cleanup_succeeded = True
        for staging_path, host in _candidate_stale_staging_targets(config, row):
            cleanup_result = _remove_stale_staging_path(
                staging_path, host=host,
                ownership_check=lambda: _assert_cleanup_ownership(connection, item_id, protected_path=staging_path),
            )
            cleanup_succeeded = cleanup_result.outcome is _StagingPathCleanupOutcome.CLEANED and cleanup_succeeded
            partial_path = partial_output_path(staging_path)
            cleanup_result = _remove_stale_staging_path(
                partial_path, host=host,
                ownership_check=lambda: _assert_cleanup_ownership(connection, item_id, protected_path=partial_path),
            )
            cleanup_succeeded = cleanup_result.outcome is _StagingPathCleanupOutcome.CLEANED and cleanup_succeeded
        if not cleanup_succeeded:
            deps.logger.warning(
                "Preserving stale staged artifact for item %s because cleanup could not reach the target.",
                item_id,
            )
            continue
        stale_ids.append(item_id)

    if not stale_ids:
        return 0
    updated_at = deps.now_iso()
    connection.execute(
        delete(staged_artifacts)
        .where(staged_artifacts.c.library_item_id.in_(stale_ids))
        .where(staged_artifacts.c.promoted_at.is_(None))
    )
    connection.execute(
        update(library_items)
        .where(library_items.c.id.in_(stale_ids))
        .where(library_items.c.status == "encoding")
        .values(status="planned", updated_at=updated_at)
    )
    return len(stale_ids)


def _active_standalone_cli_encode(connection: DBClient, library_item_id: int) -> bool:
    events = connection.execute(
        select(item_events.c.event_type, item_events.c.details_json, item_events.c.created_at)
        .where(item_events.c.library_item_id == library_item_id)
        .where(item_events.c.event_type.in_(("encoding_started", "encoding_completed", "encoding_failed",
                                            "encoding_stopped", "encoding_needs_review")))
        .order_by(item_events.c.id.desc())
    ).mappings().all()
    finished: set[tuple[str, int, str]] = set()
    for event in events:
        try:
            details = json.loads(str(event["details_json"]))
        except (TypeError, ValueError):
            continue
        if not isinstance(details, dict) or str(details.get("encode_origin") or "") not in STANDALONE_CLI_ENCODE_ORIGINS:
            continue
        owner_pid = int_value(details.get("encode_owner_pid"))
        attempt = (str(details["encode_origin"]), owner_pid, str(details.get("encode_started_at") or ""))
        if event["event_type"] != "encoding_started":
            finished.add(attempt)
            continue
        if attempt in finished:
            continue
        try:
            started_at = datetime.fromisoformat(str(event["created_at"]))
            if started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=UTC)
        except (TypeError, ValueError):
            started_at = None
        if _process_is_running(owner_pid, started_before=started_at):
            return True
    return False


def _process_is_running(process_id: int, *, started_before: datetime | None = None) -> bool:
    if process_id <= 0:
        return False
    try:
        os.kill(process_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    if started_before is not None:
        try:
            result = subprocess.run(
                ["ps", "-p", str(process_id), "-o", "lstart="], capture_output=True, encoding="utf-8", timeout=2,
                env={"PATH": os.defpath, "LC_ALL": "C", "TZ": "UTC"},
            )
            if result.returncode == 0:
                born = datetime.strptime(result.stdout.strip(), "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC)
                return born <= started_before
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    # A live PID with unprovable birth remains protected.
    return True


def _assert_cleanup_ownership(
        connection: DBClient, library_item_id: int, *, protected_path: Path | None = None,
) -> None:
    connection.commit()
    try:
        if _active_standalone_cli_encode(connection, library_item_id):
            raise RuntimeError("An active standalone encode owns this file; retry when it ends.")
        if protected_path is not None:
            current = connection.execute(
                select(staged_artifacts, library_items.c.status.label("status"))
                .join(library_items, library_items.c.id == staged_artifacts.c.library_item_id)
                .where(staged_artifacts.c.library_item_id == library_item_id)
            ).mappings().first()
            if (current is not None and current["staging_path"] is not None
                    and Path(str(current["staging_path"])) == protected_path and _staged_output_is_complete(current)):
                raise RuntimeError("This output finished during cleanup; refresh it before retrying.")
    finally:
        connection.commit()


def _staged_output_is_complete(row: Mapping[str, Any]) -> bool:
    if row.get("promoted_at") is not None:
        return True
    if str(row.get("status") or "") in {"encoded", "validated"}:
        return True
    return bool(
        str(row.get("encode_completed_at") or "").strip()
        and str(row.get("staging_fingerprint") or "").strip()
    )


def _candidate_stale_staging_targets(
        config: MediaforceConfig,
        row: Mapping[str, Any],
) -> list[tuple[Path, dict[str, Any] | None]]:
    target = staged_output_cleanup_target(config, row)
    return [target] if target is not None else []


def staged_output_cleanup_target(
        config: MediaforceConfig, row: Mapping[str, Any],
) -> tuple[Path, dict[str, Any] | None] | None:
    """Resolve saved custody without turning a former SSH copy into a local file."""
    staging_value = str(row.get("staging_path") or "").strip()
    try:
        saved_host = object_dict(json.loads(str(row.get("saved_host_json") or "{}")))
    except (ValueError, TypeError):
        saved_host = {}
    host_key = str(row.get("encode_host_key") or row.get("encode_host_label") or "").strip()
    host = host_config_for_key(config, host_key) if host_key else {}
    saved_mode = str(row.get("encode_host_mode") or saved_host.get("mode") or "").strip()
    saved_access = str(row.get("encode_media_access") or saved_host.get("media_access") or "").strip()
    if saved_mode == "ssh":
        # Configured hosts leave `mode` unset; a remote host entry means SSH unless it targets this machine.
        compatible = bool(host) and configured_remote_host_execution_mode(host) == "ssh"
        saved_endpoint = str(saved_host.get("host") or "").strip()
        if saved_endpoint and str(host.get("host") or "") != saved_endpoint:
            compatible = False
        # A label reused for another SSH endpoint does not identify the saved computer.
        if not saved_endpoint and host_key and str(host.get("host") or "") != host_key:
            compatible = False
        host = {**host, "mode": "ssh"} if compatible else {"mode": "ssh", "remote_cleanup_unavailable": True}
        host = {**host, "media_access": saved_access or "mounted"}
    elif saved_mode:
        host = {"mode": saved_mode, "media_access": saved_access or "mounted"}
    elif saved_access:
        host = {**host, "media_access": saved_access}
    if not staging_value:
        saved_root = str(saved_host.get("staging_root") or "").strip()
        rel_path = str(row.get("rel_path") or "").strip()
        if not saved_root or not rel_path:
            return None
        root = config.staging_root if saved_access == "stream" else Path(saved_root).expanduser()
        staging_value = str(root / Path(rel_path).with_suffix(f".{config.output_container}"))
    return Path(staging_value), host or None


def staged_output_cleanup_blocker(
        connection: DBClient, config: MediaforceConfig, row: Mapping[str, Any],
) -> str:
    return staged_output_cleanup_refusal(connection, config, row)[1]


def staged_output_cleanup_refusal(
        connection: DBClient, config: MediaforceConfig, row: Mapping[str, Any] | DBRow,
) -> tuple[str, str]:
    """Why a staged output can't be removed yet, as a code and a message; empty when it can.

    Only "copy_in_use" clears by itself; the other two need the path or the computer's settings restored.
    """
    target = staged_output_cleanup_target(config, row)
    if target is None:
        return "copy_path_missing", "The saved output path is unavailable; restore it before retrying cleanup."
    path, host = target
    if (object_dict(host).get("remote_cleanup_unavailable")
            and host_media_access_for_host(host) != "stream"):
        return ("remote_settings_missing",
                "The earlier remote host configuration is unavailable; restore it before retrying cleanup.")
    item_id = int(row.get("library_item_id") or row.get("id") or 0)
    active = _active_encode_outputs(connection, config, statuses=("queued", "retry_backoff", "running"))
    if (active is None or item_id in active[0]
            or str(path) in active[1] or str(partial_output_path(path)) in active[1]
            or _active_standalone_cli_encode(connection, item_id)):
        return "copy_in_use", "An active encode may own this file or its output; retry when it ends."
    return "", ""


def _remove_stale_staging_path(
        path: Path,
        *,
        host: dict[str, Any] | None = None,
        ownership_check: Callable[[], None] | None = None,
) -> _StagingPathCleanupResult:
    if ownership_check is not None:
        try:
            ownership_check()
        except RuntimeError as exc:
            return _StagingPathCleanupResult(_StagingPathCleanupOutcome.CLEANUP_DEFERRED, detail=str(exc))
    host_payload = object_dict(host)
    remote_mounted_host = (
        bool(host_payload)
        and execution_mode_for_host(host_payload) == "ssh"
        and host_media_access_for_host(host_payload) != "stream"
    )
    if remote_mounted_host and host_payload.get("remote_cleanup_unavailable"):
        return _StagingPathCleanupResult(
            _StagingPathCleanupOutcome.CLEANUP_DEFERRED,
            detail="The earlier remote host configuration is unavailable; restore it before retrying cleanup.",
        )
    if remote_mounted_host:
        result = _remove_remote_stale_staging_path(path, host_payload, ownership_check=ownership_check)
        if result.outcome is not _StagingPathCleanupOutcome.CLEANED:
            return result
        # `rm -f` also succeeds when the share is not mounted there; the controller sees the same path.
        try:
            still_present = probe_media_path(path).exists_or_raise()
        except OSError as exc:
            return _StagingPathCleanupResult(
                _StagingPathCleanupOutcome.CLEANUP_DEFERRED,
                detail=f"{path}: storage did not answer ({exc})",
            )
        if still_present:
            return _StagingPathCleanupResult(
                _StagingPathCleanupOutcome.CLEANUP_DEFERRED,
                detail=f"{path}: the encode computer reported it removed, but it is still on the share",
            )
        return result
    try:
        result = _remove_path(path)
        _prune_empty_quality_temp_dir(path.parent)
        return result
    except PermissionError as exc:
        # Access was refused outright; waiting would not change that.
        return _StagingPathCleanupResult(_StagingPathCleanupOutcome.CLEANUP_FAILED, detail=f"{path}: {exc}")
    except OSError as exc:
        # A share that dropped mid-encode fails the existence check itself (TimeoutError, errno 60).
        # Nothing was removed; the existing backoff tries again once the storage answers.
        return _StagingPathCleanupResult(
            _StagingPathCleanupOutcome.CLEANUP_DEFERRED,
            detail=f"{path}: storage did not answer ({exc})",
        )


def remove_stale_staging_path(
        path: Path,
        *,
        host: dict[str, Any] | None = None,
        ownership_check: Callable[[], None] | None = None,
) -> bool:
    return (
        _remove_stale_staging_path(path, host=host, ownership_check=ownership_check).outcome
        is _StagingPathCleanupOutcome.CLEANED
    )


def _prune_empty_quality_temp_dir(path: Path) -> None:
    if path.name.startswith(".mediaforce-ab-av1-") or path.name.startswith(".ab-av1-"):
        try:
            path.rmdir()
        except OSError:
            return


def _remove_remote_stale_staging_path(
        path: Path, host: dict[str, Any], *, ownership_check: Callable[[], None] | None = None,
) -> _StagingPathCleanupResult:
    quoted_path = shlex.quote(str(path))
    script = f"rm -f {quoted_path}"
    if path.parent.name.startswith(".mediaforce-ab-av1-") or path.parent.name.startswith(".ab-av1-"):
        quoted_parent = shlex.quote(str(path.parent))
        script = (
            f"{script}; status=$?; "
            f"if [ $status -eq 0 ] && [ -d {quoted_parent} ]; then "
            f"rmdir {quoted_parent} >/dev/null 2>&1 || true; fi; exit $status"
        )
    def check_ownership() -> None:
        if ownership_check is None:
            return
        try:
            ownership_check()
        except RuntimeError as exc:
            raise _CleanupOwnershipDeferral(str(exc)) from exc

    try:
        end_remote_output_writers(host, path, run_command=run_remote_command, ownership_check=check_ownership)
        check_ownership()
        result = run_remote_command(host, ["sh", "-lc", script], timeout=10, wake_before_connect=False)
    except RemoteHostUnreachableError as exc:
        return _StagingPathCleanupResult(
            _StagingPathCleanupOutcome.CLEANUP_DEFERRED, detail=f"{path}: {exc}", host_unreachable=True,
        )
    except _CleanupOwnershipDeferral as exc:
        return _StagingPathCleanupResult(_StagingPathCleanupOutcome.CLEANUP_DEFERRED, detail=f"{path}: {exc}")
    except Exception as exc:
        # The computer answered (or hung), but did not confirm the file is free.
        return _StagingPathCleanupResult(
            _StagingPathCleanupOutcome.CLEANUP_DEFERRED,
            detail=f"{path}: {exc}",
            check_failed=True,
        )
    if result.returncode == 0:
        return _StagingPathCleanupResult(_StagingPathCleanupOutcome.CLEANED)
    detail = (result.stderr or result.stdout or f"remote cleanup exited with status {result.returncode}").strip()
    # 255 is the SSH client's own failure; a negative status means the client was killed by a signal.
    if result.returncode == 255 or result.returncode < 0:
        unreachable = ssh_host_unreachable(result.returncode, result.stderr)
        return _StagingPathCleanupResult(
            _StagingPathCleanupOutcome.CLEANUP_DEFERRED,
            detail=f"{path}: {detail}",
            host_unreachable=unreachable,
            check_failed=not unreachable,
        )
    return _StagingPathCleanupResult(
        _StagingPathCleanupOutcome.CLEANUP_FAILED,
        detail=f"{path}: {detail}",
    )


def running_encode_job_count(connection: DBClient) -> int:
    return int(connection.execute(
        select(func.count())
        .select_from(encode_jobs)
        .where(encode_jobs.c.status == "running")
        .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
    ).scalar_one())


def resolve_encode_job_for_display(
        connection: DBClient,
        job: dict[str, Any] | None,
        deps: EncodeQueueRuntimeDeps,
) -> dict[str, Any] | None:
    if job is None:
        return None
    if str(job.get("job_kind") or "single") != "folder":
        return job
    return aggregate_encode_parent_job(connection, job, deps)


def sync_encode_job_parent(connection: DBClient, job: dict[str, Any], deps: EncodeQueueRuntimeDeps | None = None) -> dict[str, Any] | None:
    if str(job.get("job_kind") or "single") != "shard":
        return None
    parent_job_id = str(job.get("parent_job_id") or "").strip()
    if not parent_job_id:
        return None
    parent = load_encode_job(connection, parent_job_id)
    if parent is None:
        return None
    aggregated = aggregate_encode_parent_job(connection, parent, deps)
    save_encode_job(connection, aggregated)
    return aggregated


def aggregate_encode_parent_job(
        connection: DBClient,
        job: dict[str, Any],
        deps: EncodeQueueRuntimeDeps | None,
) -> dict[str, Any]:
    children = list_child_encode_jobs(connection, str(job["job_id"]))
    if not children:
        return dict(job)

    updated_at = deps.now_iso() if deps else timestamp()
    running_children = [child for child in children if str(child.get("status") or "") == "running"]
    queued_children = [
        child for child in children if str(child.get("status") or "") in {"queued", "retry_backoff"}
    ]
    completed_children = [child for child in children if str(child.get("status") or "") == "completed"]
    attention_children = [child for child in children if str(child.get("status") or "") == "needs_attention"]
    stopped_children = [child for child in children if str(child.get("status") or "") == "stopped"]
    failed_children = [child for child in children if str(child.get("status") or "") == "failed"]

    if running_children:
        status = "running"
    elif attention_children:
        status = "needs_attention"
    elif any(str(child.get("status") or "") == "retry_backoff" for child in children):
        status = "retry_backoff"
    elif queued_children:
        status = "queued"
    elif len(completed_children) == len(children):
        status = "completed"
    elif stopped_children:
        status = "stopped"
    elif failed_children:
        status = "failed"
    else:
        status = str(job.get("status") or "queued")

    total_duration_seconds = 0.0
    total_item_count = 0
    completed_duration_seconds = 0.0
    completed_item_count = 0
    remaining_duration_seconds = 0.0
    aggregate_speed = 0.0
    aggregate_fps = 0.0
    recoverable_item_count = 0
    left_out_duration_seconds = 0.0
    left_out_needs_attention_item_count = 0
    left_out_failed_item_count = 0
    speed_reporting_children = 0
    running_progress_states: list[str] = []
    running_schedule_deadlines: list[tuple[datetime, str]] = []
    active_hosts: list[dict[str, Any]] = []
    seen_host_keys: set[str] = set()
    current_items: list[str] = []
    manifest_items_cache: dict[Path, list[dict[str, Any]] | None] = {}
    # A child being worked again (a retried shard, or a re-encode after a size miss) restarts its own
    # progress at zero. Hold the season at what it had reached until that child catches up again.
    previous_progress_floor = object_dict(object_dict(job.get("progress")).get("child_progress_floor_seconds"))
    progress_floor: dict[str, float] = {}
    for child in children:
        progress = object_dict(child.get("progress"))
        child_totals = encode_job_manifest_totals(child, manifest_items_cache=manifest_items_cache)
        child_total_duration_seconds = float_value(
            progress.get("total_duration_seconds") or child_totals.get("total_duration_seconds")
        )
        child_total_item_count = int_value(progress.get("total_item_count") or child_totals.get("total_item_count") or child.get("item_count"))
        child_completed_duration_seconds = float_value(progress.get("overall_completed_duration_seconds"))
        if str(child.get("status") or "") == "completed":
            child_completed_duration_seconds = child_total_duration_seconds
            child_completed_item_count = child_total_item_count
        else:
            child_completed_item_count = int_value(progress.get("completed_item_count"))
        child_shown_duration_seconds = min(child_completed_duration_seconds, child_total_duration_seconds)
        if str(child.get("status") or "") in {"running", "queued", "retry_backoff"}:
            child_shown_duration_seconds = min(
                max(child_shown_duration_seconds, float_value(previous_progress_floor.get(str(child["job_id"])))),
                child_total_duration_seconds,
            )
            if child_shown_duration_seconds > 0:
                progress_floor[str(child["job_id"])] = child_shown_duration_seconds
        total_duration_seconds += child_total_duration_seconds
        total_item_count += child_total_item_count
        completed_duration_seconds += child_shown_duration_seconds
        completed_item_count += min(child_completed_item_count, child_total_item_count)
        child_remaining_duration_seconds = max(child_total_duration_seconds - child_completed_duration_seconds, 0.0)
        if str(child.get("status") or "") in {"needs_attention", "failed", "stopped"}:
            recoverable_item_count += child_total_item_count
            # Nothing runs this part until someone acts, so the estimate leaves it out and says so.
            left_out_duration_seconds += child_remaining_duration_seconds
            if str(child.get("status") or "") == "needs_attention":
                left_out_needs_attention_item_count += child_total_item_count
            else:
                left_out_failed_item_count += child_total_item_count
        else:
            remaining_duration_seconds += child_remaining_duration_seconds
        speed = float_value(progress.get("speed"))
        child_progress_state = str(progress.get("progress_state") or "").strip().lower()
        if str(child.get("status") or "") == "running" and child_progress_state:
            running_progress_states.append(child_progress_state)
        if str(child.get("status") or "") == "running":
            schedule_deadline_text = str(child.get("schedule_close_deadline_at") or "").strip()
            if schedule_deadline_text:
                try:
                    schedule_deadline = parse_schedule_close_deadline(schedule_deadline_text)
                except ValueError:
                    schedule_deadline = None
                if schedule_deadline is not None:
                    running_schedule_deadlines.append((schedule_deadline, schedule_deadline_text))
        if str(child.get("status") or "") == "running" and speed > 0:
            aggregate_speed += speed
            speed_reporting_children += 1
        fps = float_value(progress.get("fps"))
        if str(child.get("status") or "") == "running" and fps > 0:
            aggregate_fps += fps
        host_payload = object_dict(child.get("host"))
        host_key = str(host_payload.get("key") or host_payload.get("host") or host_payload.get("label") or "").strip()
        if str(child.get("status") or "") == "running" and host_key and host_key not in seen_host_keys:
            seen_host_keys.add(host_key)
            active_hosts.append(host_payload)
        current_item = str(progress.get("current_item_rel_path") or "").strip()
        if str(child.get("status") or "") == "running" and current_item:
            current_items.append(current_item)

    percent_complete = (
        min(completed_duration_seconds / total_duration_seconds, 1.0) * 100.0
        if total_duration_seconds > 0
        else 0.0
    )
    eta_speed = aggregate_speed
    if 0 < speed_reporting_children < len(running_children):
        eta_speed *= len(running_children) / speed_reporting_children
    eta_seconds = (remaining_duration_seconds / eta_speed) if eta_speed > 0 else None
    progress_state = {
        "running": "running",
        "completed": "completed",
        "queued": "queued",
        "retry_backoff": "queued",
        "needs_attention": "needs_attention",
        "stopped": "stopped",
        "failed": "failed",
    }.get(status, "queued")
    phase_label = None
    if (
        status == "running"
        and running_progress_states
        and len(running_progress_states) == len(running_children)
        and all(state in {"quality_search", "starting"} for state in running_progress_states)
    ):
        if "quality_search" in running_progress_states:
            progress_state = "quality_search"
            phase_label = "Searching quality"
        else:
            progress_state = "starting"
    progress = {
        "total_item_count": total_item_count,
        "completed_item_count": min(completed_item_count, total_item_count),
        "total_duration_seconds": total_duration_seconds,
        "completed_duration_seconds": completed_duration_seconds,
        "overall_completed_duration_seconds": completed_duration_seconds,
        "remaining_duration_seconds": max(remaining_duration_seconds, 0.0),
        "left_out_duration_seconds": left_out_duration_seconds,
        "left_out_needs_attention_item_count": left_out_needs_attention_item_count,
        "left_out_failed_item_count": left_out_failed_item_count,
        "percent_complete": percent_complete,
        "speed": aggregate_speed or None,
        "eta_speed": eta_speed or None,
        "fps": aggregate_fps or None,
        "eta_seconds": eta_seconds,
        "progress_state": progress_state,
        "phase_label": phase_label,
        "current_item_rel_path": current_items[0] if len(current_items) == 1 else None,
        "active_host_labels": [
            str(host.get("label") or host.get("key") or host.get("host") or "").strip()
            for host in active_hosts
            if str(host.get("label") or host.get("key") or host.get("host") or "").strip()
        ],
        "updated_at": updated_at,
    }
    failure_analyses: list[dict[str, Any]] = []
    failure_indexes: list[int] = []
    for child in attention_children + failed_children + stopped_children:
        failure_analysis = object_dict(object_dict(child.get("progress")).get("failure_analysis"))
        if not failure_analysis:
            continue
        child_item_analyses = [object_dict(item) for item in object_list(failure_analysis.get("item_analyses"))]
        if child_item_analyses:
            failure_analyses.extend(child_item_analyses)
        else:
            failure_analyses.append(failure_analysis)
        for index in object_list(failure_analysis.get("manifest_indexes")):
            if isinstance(index, int) and index >= 0:
                failure_indexes.append(index)
    if failure_analyses:
        if not failure_indexes:
            failure_indexes = [
                int_value(analysis.get("manifest_index"))
                for analysis in failure_analyses
                if int_value(analysis.get("manifest_index")) >= 0
            ]
        progress["failure_analysis"] = _aggregate_quality_failure_analysis(
            sorted(set(failure_indexes)),
            failure_analyses,
        )
    # Stored inside progress because the dashboard lists parents from their saved rows, and only
    # progress survives the save beside the real columns.
    progress["child_progress_floor_seconds"] = progress_floor
    progress["retrying_shard_count"] = sum(
        1 for child in children if str(child.get("status") or "") == "retry_backoff"
    )
    progress["unfinished_breakdown"] = _unfinished_child_breakdown(children)
    waiting_reason = None
    if not running_children:
        for child in children:
            waiting_reason = str(child.get("waiting_reason") or "").strip() or None
            if waiting_reason:
                break
    terminal_reason = None
    for child in attention_children + failed_children + stopped_children:
        terminal_reason = str(child.get("terminal_reason") or child.get("last_failure_kind") or "").strip() or None
        if terminal_reason:
            break
    error = None
    # A stopped episode in a season that is still working is listed in the unfinished breakdown;
    # its "stopped" message would read as the whole season having stopped.
    error_children = attention_children + failed_children
    if status not in ACTIVE_ENCODE_JOB_STATUSES:
        error_children += stopped_children
    for child in error_children:
        error = str(child.get("error") or "").strip() or None
        if error:
            break
    started_candidates = [
        str(child.get("started_at") or "").strip() for child in children if str(child.get("started_at") or "").strip()
    ]
    finished_candidates = [
        str(child.get("finished_at") or "").strip() for child in children if str(child.get("finished_at") or "").strip()
    ]
    aggregated = {
        **job,
        "status": status,
        # Folder aggregate rows are display-only and must not count as runnable host work.
        "host": {},
        "progress": progress,
        "waiting_reason": waiting_reason,
        "terminal_reason": terminal_reason,
        "error": error,
        "schedule_close_deadline_at": (
            min(running_schedule_deadlines, key=lambda candidate: candidate[0])[1]
            if running_schedule_deadlines
            else None
        ),
        "started_at": min(started_candidates) if started_candidates else job.get("started_at"),
        "finished_at": max(finished_candidates) if len(finished_candidates) == len(children) else None,
        "updated_at": updated_at,
        "active_hosts": active_hosts,
        "running_shard_count": len(running_children),
        "queued_shard_count": len(queued_children),
        "completed_shard_count": len(completed_children),
        "shard_count": len(children),
        "recoverable_item_count": recoverable_item_count,
    }
    return aggregated


_UNFINISHED_REASON_LABELS = {
    "retrying": "trying again soon",
    "stopped": "stopped",
    NO_QUALITY_SAFE_CANDIDATE: "no smaller size kept the picture looking right",
    "quality_floor_size_conflict": "waiting for your OK to use more space",
    "size_exception_declined": "kept as the original, your choice",
    "final_size_target_miss": "didn't pass the final size check",
    "controller_database_busy": "hit a busy moment in Mediaforce",
    "storage_io": "had trouble reading or writing media",
    "host_unavailable": "computer unavailable",
    "ssh_transport": "couldn't connect to a computer",
    REMOTE_QUALITY_TIMEOUT_FAILURE_KIND: "measuring quality ran too long on a computer",
    CONTAINMENT_UNPROVEN_FAILURE_KIND: "waiting for a computer to be checked",
    "unknown": "stopped on an error Mediaforce didn't recognize",
    "controller_storage_unavailable": "couldn't reach its storage",
    "controller_media_access": "couldn't reach its storage",
    "host_configuration": "a computer had a setup problem",
    "host_scratch": "a computer had trouble with its work folder",
    "stale_lease": "a computer stopped reporting in",
    "worker_restart": "Mediaforce restarted",
    "unreadable_output": "the compressed copy couldn't be read",
    OUTPUT_NOT_VISIBLE_FAILURE_KIND: "this Mac couldn't see the finished copy",
    "target_size_needs_review": "didn't pass the size check",
    "needs_review": "waiting for you to take a look",
}
# Queued files wait for the scheduler; group its sentences under short plain labels, first match
# wins. Some waits only end when the owner acts, so they count as needing the owner. A reason that
# matches none of these keeps its own words so no distinct reason is folded into another.
_WAITING_REASON_PATTERNS: tuple[tuple[str, str, bool, tuple[str, ...]], ...] = (
    ("schedule_too_short", "longer than every work window", True, (HOST_WINDOW_IMPOSSIBLE_MARKER,)),
    ("plan_rebuild", "needs its plan rebuilt", True, ("reserve inputs",)),
    ("storage_repair", "storage to mount or repair", True, ("cannot measure", "mount or repair")),
    ("storage_reconnect", "storage to reconnect", True, ("reconnect storage", "mount the storage")),
    ("waiting_free_space", "waiting for free space", False, ("free-space reserve",)),
    ("waiting_schedule", "waiting for a scheduled time", False, (
        COMPUTER_WORK_WINDOW_WAITING_REASON, SCHEDULE_CLOSE_WAITING_REASON.casefold(), HOST_WINDOW_TOO_SHORT_REASON,
    )),
    ("waiting_cooldown", "waiting for a computer to recover", False, ("to recover from repeated failures",)),
    ("waiting_computer", "waiting for a free computer", False, (
        "finish its current work", "an available computer", "a computer allowed to",
    )),
    ("waiting_cleanup", "waiting to clean up a failed attempt", False, ("header-only output", "unfinished file it left")),
)
OWNER_CHILD_STATUSES = frozenset({"needs_attention", "failed", "stopped"})
_UNFINISHED_BREAKDOWN_ITEM_LIMIT = 5


def unfinished_child_reason(child: Mapping[str, Any]) -> tuple[str, str, bool]:
    """The child's reason key, its plain label, and whether only the owner can end it."""
    status = str(child.get("status") or "")
    if status == "queued":
        waiting_reason = " ".join(str(child.get("waiting_reason") or "").split())
        if not waiting_reason:
            return "waiting_turn", "waiting for their turn", False
        lowered = waiting_reason.lower()
        for reason, label, needs_owner, needles in _WAITING_REASON_PATTERNS:
            if any(needle in lowered for needle in needles):
                return reason, label, needs_owner
        return f"waiting:{waiting_reason}", waiting_reason, False
    if status == "retry_backoff":
        computer = str(object_dict(child.get("progress")).get(WAITING_FOR_COMPUTER_PROGRESS_KEY) or "").strip()
        if computer:
            return f"waiting_for_computer:{computer}", f"waiting for {computer} to be available", False
        return "retrying", _UNFINISHED_REASON_LABELS["retrying"], False
    if status == "stopped" and child.get("terminal_reason") == KEPT_ORIGINAL_TERMINAL_REASON:
        return KEPT_ORIGINAL_TERMINAL_REASON, _UNFINISHED_REASON_LABELS["size_exception_declined"], False
    if status == "stopped" and child.get("terminal_reason") == STARTS_OVER_TERMINAL_REASON and _stopped_hold_is_rechecked(child):
        return CONTAINMENT_UNPROVEN_FAILURE_KIND, _UNFINISHED_REASON_LABELS[CONTAINMENT_UNPROVEN_FAILURE_KIND], False
    if status == "stopped" and child.get("terminal_reason") == CONTROLLER_RESTART_STOP_REASON:
        # Still stopped after a restart: its earlier encode is not confirmed ended, or it was on its
        # last attempt. Each computer gets its own line so the owner knows where to look.
        if object_dict(child.get("progress")).get("restart_stop_last_attempt"):
            return "restart_stopped_last_attempt", "stopped by a restart on its last try", True
        host_label = _restart_stop_names(child)[1]
        return f"restart_stopped:{host_label}", f"stopped by a restart; check {host_label}", True
    reason = "stopped" if status == "stopped" else _attention_child_reason(child)
    return reason, _UNFINISHED_REASON_LABELS[reason], reason != "size_exception_declined"


def stopped_size_search_file(child: Mapping[str, Any]) -> EncodeRunFile | None:
    if (child.get("status") not in {"failed", "needs_attention"} or child.get("job_kind") not in {"single", "shard"}
            or (unfinished_child_reason(child)[0] != NO_QUALITY_SAFE_CANDIDATE and size_exception_question(child) is None)):
        return None
    files = encode_run_manifest_files(child, strict_indexes=True)
    return files[0] if len(files) == 1 and files[0].library_item_id > 0 and files[0].rel_path else None


def larger_search_goal(item: Mapping[str, Any]) -> int | None:
    if object_dict(object_dict(item.get("compression_escalation")).get("evidence")).get("observed_bytes") is None and (
            item.get("size_search_base_policy") and object_dict(object_dict(item.get("resolved_policy")).get("video")).get("min_crf") == 0):
        return None
    goal = item_output_size_goal(item)
    target = int_value(goal.get("target_size_bytes"))
    extra = int_value(goal.get("normalized_track_extra_bytes"))
    ledger = object_dict(item.get("stream_budget_ledger"))
    limit = int_value(object_dict(ledger.get("source_relative_cap")).get("total_cap_bytes"))
    source = int_value(item.get("source_size_bytes"))
    proposed = min(round((target - extra) * QUALITY_FLOOR_EXCEPTION_MAX_GROWTH) + extra, limit or source, source - 1)
    return proposed if 0 < target < proposed else None


def size_exception_question(child: Mapping[str, Any]) -> dict[str, Any] | None:
    """The one-file size question a waiting child puts to the owner, or None when it has none.

    Only a quality-floor conflict beyond the automatic allowance asks it: the automatic retry
    handles the rest, and a goal the saved compression intent cannot authorize needs that goal
    confirmed first.
    """
    if child.get("status") != "needs_attention" or _attention_child_reason(child) == NO_QUALITY_SAFE_CANDIDATE:
        return None
    analysis = object_dict(object_dict(child.get("progress")).get("failure_analysis"))
    if (
            str(analysis.get("kind") or "") != "quality_floor_size_conflict"
            or str(analysis.get("retry_strategy") or "") != "needs_operator_approval"
            or "compression_authorization" in analysis
            or object_dict(analysis.get("owner_size_decision"))
    ):
        return None
    goal_bytes = int_value(analysis.get("target_size_bytes"))
    safe_bytes = int_value(analysis.get("proposed_target_size_bytes"))
    rel_path = str(analysis.get("item_rel_path") or "").strip()
    if goal_bytes <= 0 or safe_bytes <= goal_bytes or not rel_path:
        return None
    return {
        "job_id": str(child.get("job_id") or ""),
        "rel_path": rel_path,
        "goal_bytes": goal_bytes,
        "smallest_quality_safe_bytes": safe_bytes,
        # Why the goal does not fit: every size inside it breaks the quality floor, or no setting lands
        # inside it while a slightly larger and a slightly smaller one both keep the picture right.
        "reason": (
            SIZE_QUESTION_NO_SETTING_FITS
            if str(analysis.get("reason") or "") == QUALITY_SAFE_BRACKET_MISS_REASON
            else SIZE_QUESTION_QUALITY_NEEDS_MORE
        ),
    }


def _attention_child_reason(child: Mapping[str, Any]) -> str:
    analysis = object_dict(object_dict(child.get("progress")).get("failure_analysis"))
    if size_answer_keeps_original(analysis):
        return "size_exception_declined"
    analysis_kind = str(analysis.get("kind") or "")
    error = str(child.get("error") or "")
    if analysis_kind == "quality_floor_size_conflict" and no_reachable_quality_setting(error):
        return NO_QUALITY_SAFE_CANDIDATE
    # A picture that could not be verified retries as an unrecognized error, which replaces its
    # message; the reason stays in the saved detail, and the file still points to its original.
    if NO_QUALITY_SAFE_CANDIDATE in str(object_dict(child.get("progress")).get("failure_detail") or ""):
        return NO_QUALITY_SAFE_CANDIDATE
    if analysis_kind in _UNFINISHED_REASON_LABELS:
        return analysis_kind
    # Children recorded before these failures had their own kinds still carry the original message.
    if no_reachable_quality_setting(error):
        return NO_QUALITY_SAFE_CANDIDATE
    if QUALITY_FLOOR_CONFLICT_RE.search(error):
        return "quality_floor_size_conflict"
    if FINAL_SIZE_MISS_RE.search(error):
        return "final_size_target_miss"
    if is_database_busy_failure(error):
        return "controller_database_busy"
    failure_kind = str(child.get("last_failure_kind") or "")
    return failure_kind if failure_kind in _UNFINISHED_REASON_LABELS else "needs_review"


def _unfinished_child_breakdown(children: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group every file that is not running or finished by why, so one reason never hides the rest.

    Counts are files, not queue parts. Groups that need the owner come first.
    """
    groups: dict[str, dict[str, Any]] = {}
    for child in children:
        status = str(child.get("status") or "")
        if status not in OWNER_CHILD_STATUSES | {"retry_backoff", "queued"}:
            continue
        reason, label, needs_owner = unfinished_child_reason(child)
        group = groups.setdefault(
            reason,
            {
                "reason": reason,
                "label": label,
                "count": 0,
                "needs_owner": needs_owner,
                # The owner already answered for these files; they are listed, not waiting.
                "owner_choice": reason in {"size_exception_declined", KEPT_ORIGINAL_TERMINAL_REASON},
                "items": [],
                "child_job_ids": [],
            },
        )
        if child.get("job_id"):
            group["child_job_ids"].append(str(child["job_id"]))
        indexes = child.get("manifest_indexes")
        group["count"] += len(indexes) if isinstance(indexes, list) and indexes else max(
            int_value(child.get("item_count")), 1,
        )
        progress = object_dict(child.get("progress"))
        rel_path = str(
            object_dict(progress.get("failure_analysis")).get("item_rel_path")
            or progress.get("current_item_rel_path")
            or ""
        ).strip()
        if rel_path and len(group["items"]) < _UNFINISHED_BREAKDOWN_ITEM_LIMIT:
            group["items"].append(rel_path)
        question = size_exception_question(child)
        # Every file asks its own question, so none is capped away behind the item preview.
        if question is not None:
            group.setdefault("size_questions", []).append(question)
    return sorted(
        groups.values(),
        key=lambda entry: (not entry["needs_owner"], -int(entry["count"]), str(entry["reason"])),
    )


def encode_job_manifest_totals(
        job: dict[str, Any],
        *,
        manifest_items_cache: dict[Path, list[dict[str, Any]] | None] | None = None,
) -> dict[str, Any]:
    manifest_path = Path(str(job.get("manifest_path") or "")).expanduser()
    fallback_item_count = int_value(job.get("item_count"))
    if manifest_items_cache is not None and manifest_path in manifest_items_cache:
        manifest_items = manifest_items_cache[manifest_path]
    else:
        manifest_items = None
        if manifest_path.exists():
            try:
                payload = json.loads(manifest_path.read_text())
            except (OSError, json.JSONDecodeError):
                pass
            else:
                manifest_items = [object_dict(item) for item in object_list(payload.get("items"))]
        if manifest_items_cache is not None:
            manifest_items_cache[manifest_path] = manifest_items
    if manifest_items is None:
        return {
            "total_item_count": fallback_item_count,
            "total_duration_seconds": 0.0,
            "total_source_size_bytes": 0,
        }
    indexes = _manifest_indexes_for_job(job, manifest_items)
    items = [manifest_items[index] for index in indexes if 0 <= index < len(manifest_items)]
    return {
        "total_item_count": len(items) or fallback_item_count,
        "total_duration_seconds": sum(float_value(item.get("duration_seconds")) for item in items),
        "total_source_size_bytes": sum(int_value(item.get("source_size_bytes")) for item in items),
    }


def _manifest_indexes_for_job(job: dict[str, Any], manifest_items: list[dict[str, Any]]) -> list[int]:
    return encode_run_manifest_indexes(job, len(manifest_items))


def transition_encode_job_schedule_close(
        connection: DBClient, config: MediaforceConfig, job: dict[str, Any], deps: EncodeQueueRuntimeDeps,
        *, expected_worker_id: str | None = None, expected_started_at: str | None = None,
) -> bool:
    connection.commit()
    try:
        with _locked_encode_dispatch(connection), _locked_manifest_cleanup(Path(str(job["manifest_path"]))):
            return _transition_encode_job_schedule_close(
                connection, config, job, deps, expected_worker_id=expected_worker_id,
                expected_started_at=expected_started_at,
            )
    except BlockingIOError:
        # Release the finished worker without touching files owned by the
        # cleanup holding the lock. Retry retains its host and must clean first.
        return _transition_encode_job_schedule_close(
            connection, config, job, deps, expected_worker_id=expected_worker_id,
            expected_started_at=expected_started_at, cleanup_deferred=True,
        )


def _transition_encode_job_schedule_close(
        connection: DBClient,
        config: MediaforceConfig,
        job: dict[str, Any],
        deps: EncodeQueueRuntimeDeps,
        *,
        expected_worker_id: str | None = None,
        expected_started_at: str | None = None,
        cleanup_deferred: bool = False,
) -> bool:
    if str(job.get("status") or "") != "running" or bool(job.get("bypass_schedule")):
        return False
    if expected_worker_id is not None and str(job.get("worker_id") or "") != expected_worker_id:
        return False

    connection.commit()
    current_job = load_encode_job(connection, str(job["job_id"]))
    if current_job is None or str(current_job.get("status") or "") != "running":
        connection.rollback()
        return False
    if bool(current_job.get("bypass_schedule")):
        connection.rollback()
        return False
    if expected_worker_id is not None and str(current_job.get("worker_id") or "") != expected_worker_id:
        connection.rollback()
        return False
    # A queue thread reuses its worker id, so the claim's start time shows whether this is still its attempt.
    if expected_started_at is not None and str(current_job.get("started_at") or "") != expected_started_at:
        connection.rollback()
        return False
    snapshot = stable_json_hash(current_job)
    job = current_job
    completed = encode_job_outputs_completed(connection, job)
    connection.commit()
    assigned_host = object_dict(job.get("host"))
    cleanup = _EncodeRetryArtifactCleanupResult(
        _EncodeRetryArtifactCleanupOutcome.CLEANUP_DEFERRED if cleanup_deferred
        else _EncodeRetryArtifactCleanupOutcome.CLEANED,
    )
    if not completed and not cleanup_deferred:
        cleanup = _cleanup_encode_retry_artifacts(
            connection,
            manifest_path=Path(str(job["manifest_path"])),
            indexes=job.get("manifest_indexes"),
            host=assigned_host,
            commit_between_items=True,
            cleanup_lock_held=True,
            expected_job=job,
            deps=deps,
            config=config,
        )
    connection.commit()
    connection.exec_driver_sql("BEGIN IMMEDIATE")
    current_job = load_encode_job(connection, str(job["job_id"]))
    if current_job is None or stable_json_hash(current_job) != snapshot:
        connection.rollback()
        return False
    job = current_job
    if encode_job_outputs_completed(connection, job):
        job.update(
            {
                "status": "completed",
                "finished_at": deps.now_iso(),
                "process_pid": None,
                "leased_at": None,
                "lease_expires_at": None,
                "heartbeat_at": None,
                "worker_id": None,
                "schedule_close_deadline_at": None,
                "retry_not_before": None,
                "waiting_reason": None,
                "terminal_reason": None,
                "last_failure_kind": None,
                "last_host": _reset_host_failure_streak(job),
                "host_cooldown_until": None,
                "error": None,
                "progress": _finalize_encode_job_progress(job, deps=deps, terminal_state="completed"),
                "updated_at": deps.now_iso(),
            }
        )
        save_encode_job(connection, job)
        sync_encode_job_parent(connection, job, deps)
        connection.commit()
        return True
    progress = _initial_encode_job_progress(job, deps)
    progress["progress_state"] = "schedule_waiting"
    job.update(
        {
            "status": "queued",
            "started_at": None,
            "finished_at": None,
            "process_pid": None,
            "leased_at": None,
            "lease_expires_at": None,
            "heartbeat_at": None,
            "worker_id": None,
            "schedule_close_deadline_at": None,
            "attempt_count": max(int_value(job.get("attempt_count")) - 1, 0),
            "retry_not_before": None,
            "waiting_reason": SCHEDULE_CLOSE_WAITING_REASON,
            "terminal_reason": None,
            "last_failure_kind": None,
            "host_cooldown_until": None,
            "host": {},
            "error": None,
            "progress": progress,
            "updated_at": deps.now_iso(),
        }
    )
    if cleanup.outcome is not _EncodeRetryArtifactCleanupOutcome.CLEANED:
        job.update({
            "status": "retry_backoff",
            "host": assigned_host,
            "retry_not_before": (datetime.now(tz=UTC) + timedelta(
                seconds=deps.encode_job_retry_base_delay_seconds,
            )).isoformat(timespec="seconds"),
            "waiting_reason": "Waiting to stop the earlier attempt and remove its unfinished file before retrying.",
        })
    save_encode_job(connection, job)
    sync_encode_job_parent(connection, job, deps)
    connection.commit()
    return True


def encode_job_outputs_completed(connection: DBClient, job: dict[str, Any]) -> bool:
    manifest_path = Path(str(job.get("manifest_path") or "").strip())
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    manifest_items = [object_dict(item) for item in object_list(manifest.get("items"))]
    indexes = _manifest_indexes_for_job(job, manifest_items)
    if not indexes:
        return False
    job_id = str(job.get("job_id") or "")
    for index in indexes:
        item = manifest_items[index]
        library_item_id = int_value(item.get("library_item_id"))
        if library_item_id <= 0:
            return False
        row = connection.execute(
            select(
                staged_artifacts.c.item_index,
                staged_artifacts.c.encode_job_id,
                staged_artifacts.c.staging_path,
                staged_artifacts.c.staging_fingerprint,
                staged_artifacts.c.promoted_at,
                library_items.c.status,
            )
            .select_from(
                staged_artifacts.join(
                    library_items,
                    library_items.c.id == staged_artifacts.c.library_item_id,
                )
            )
            .where(staged_artifacts.c.library_item_id == library_item_id)
        ).mappings().fetchone()
        if row is None:
            return False
        if row["promoted_at"] is not None and str(row["status"] or "") == "promoted":
            continue
        if str(row["encode_job_id"] or "") != job_id:
            return False
        if row["item_index"] is None or int_value(row["item_index"]) != index:
            return False
        if not str(row["staging_fingerprint"] or "").strip():
            return False
        if str(row["status"] or "") not in {"encoded", "validated"}:
            return False
        host = object_dict(job.get("host"))
        staging_path = Path(str(row["staging_path"] or ""))
        if (
                execution_mode_for_host(host) != "ssh"
                or host_media_access_for_host(host) == "stream"
        ):
            probe = probe_media_path(staging_path)
            if probe.info is None and not probe.unavailable:
                return False
    return True


def _encode_job_outputs_completed_by_id(config: MediaforceConfig, job_id: str) -> bool:
    with open_db(config.paths.db_path) as connection:
        current_job = load_encode_job(connection, job_id)
        return current_job is not None and encode_job_outputs_completed(connection, current_job)


def _worker_may_write_terminal_state(
        job: Mapping[str, Any],
        worker_id: str,
        *,
        claimed_attempt: int,
        claimed_started_at: str,
        failure_kind: str | None,
) -> bool:
    """A worker writes its outcome unless another attempt now owns the job or a reclaim already requeued it."""
    # A queue thread reuses its worker id, and a schedule close gives an attempt back, so the attempt
    # number and the claim's start time together tell this attempt from a newer one, running or finished.
    if (
            int_value(job.get("attempt_count")) != claimed_attempt
            or str(job.get("started_at") or "") != claimed_started_at
    ):
        return False
    status = str(job.get("status") or "")
    if status == "running":
        return str(job.get("worker_id") or "") in {"", worker_id}
    # The reclaim has already recorded this stale lease and scheduled the retry; recording it twice
    # would spend a second attempt.
    return failure_kind != "stale_lease"


def transition_encode_job_failure(
        connection: DBClient,
        config: MediaforceConfig,
        job: dict[str, Any],
        deps: EncodeQueueRuntimeDeps,
        *,
        failure_kind: str,
        error_message: str,
        failure: Exception | None = None,
) -> None:
    now = datetime.now(tz=UTC)
    now_iso = now.isoformat(timespec="seconds")
    assigned_host = object_dict(job.get("host"))
    previous_last_host = object_dict(job.get("last_host"))
    attempt_count = int_value(job.get("attempt_count"))
    failure_kind = _storage_stop_kind_for_stop_signal(config, failure_kind, error_message, assigned_host)
    failure_analysis = _encode_failure_analysis(job, failure_kind=failure_kind, error_message=error_message)
    auto_policy_retry = _apply_auto_quality_policy_retry(job, failure_analysis)
    waits_for_quality_run = _record_quality_containment(
        config, job, failure_kind=failure_kind, failure=failure, error_message=error_message,
    ) and attempt_count < deps.encode_job_max_attempts
    storage_outage = _storage_outage_explains_failure(config, failure_kind, assigned_host)
    retryable = (waits_for_quality_run or storage_outage
                 or _encode_failure_is_retryable(failure_kind, error_message, assigned_host))
    if auto_policy_retry:
        retryable = True
    slept_from_dark_wake = _slept_from_dark_wake(failure)
    host_related = _encode_failure_is_host_related(failure_kind, error_message, assigned_host) and not slept_from_dark_wake
    retry_beyond_attempt_cap = storage_outage or (not slept_from_dark_wake and _encode_failure_retries_after_attempt_cap(
        failure_kind,
        error_message,
        assigned_host,
    ))
    # An unrecognised error is often a raw tool log: the owner sees a plain summary, and the
    # raw text stays on the job for diagnosis.
    owner_error = UNKNOWN_ENCODE_FAILURE_MESSAGE if failure_kind == "unknown" else error_message
    if failure_kind == REMOTE_QUALITY_TIMEOUT_FAILURE_KIND:
        owner_error = f"{error_message} {REMOTE_QUALITY_TIMEOUT_RETRY_NOTE}"
    if waits_for_quality_run:
        owner_error = error_message.replace(CONTAINMENT_UNPROVEN_OWNER_STEP, QUALITY_RUN_RECHECK_NOTE)
    job.update(
        {
            "process_pid": None,
            "leased_at": None,
            "lease_expires_at": None,
            "heartbeat_at": None,
            "worker_id": None,
            "schedule_close_deadline_at": None,
            "last_failure_kind": failure_kind,
            "last_failure_at": now_iso,
            "error": owner_error,
            "last_host": _encode_failure_last_host_payload(
                assigned_host,
                previous_last_host=previous_last_host,
                host_related=host_related,
            ),
            "updated_at": now_iso,
        }
    )

    if retryable and (attempt_count < deps.encode_job_max_attempts or retry_beyond_attempt_cap):
        retry_delay = _encode_job_retry_delay_seconds(min(attempt_count, deps.encode_job_max_attempts), deps)
        retry_not_before = (now + timedelta(seconds=retry_delay)).isoformat(timespec="seconds")
        retry_reason = _encode_retry_waiting_reason(
            failure_kind=failure_kind,
            retry_not_before=retry_not_before,
        )
        if auto_policy_retry and failure_analysis:
            retry_reason = f"retrying after measured policy adjustment at {retry_not_before}"
        job.update(
            {
                "status": "retry_backoff",
                "finished_at": None,
                "retry_not_before": retry_not_before,
                "waiting_reason": retry_reason,
                "terminal_reason": None,
                "attempt_count": max(attempt_count - 1, 0) if retry_beyond_attempt_cap else attempt_count,
                # A file that did not fit a computer's scratch folder tries another computer next. Only this
                # job avoids it: the global block counts host-related failures, and a smaller file may still fit.
                "host_cooldown_until": (
                    (now + timedelta(seconds=deps.encode_host_cooldown_seconds)).isoformat(timespec="seconds")
                    if (host_related or failure_kind == "host_scratch") and assigned_host
                    else None
                ),
                "progress": _finalize_encode_job_progress(job, deps=deps, terminal_state="retry_backoff"),
            }
        )
        _attach_failure_analysis_to_progress(job, failure_analysis)
        _attach_unknown_failure_detail(job, failure_kind, error_message)
        save_encode_job(connection, job)
        sync_encode_job_parent(connection, job, deps)
        connection.commit()
        _cleanup_encode_retry_artifacts(
            connection,
            manifest_path=Path(str(job["manifest_path"])),
            indexes=job.get("manifest_indexes"),
            host=assigned_host,
            expected_job=job,
            deps=deps,
            config=config,
        )
        connection.commit()
        return

    terminal_reason = "max_attempts_exhausted" if retryable else failure_kind
    if failure_kind == "unknown":
        job["error"] = UNKNOWN_ENCODE_FAILURE_EXHAUSTED_MESSAGE
    elif failure_kind == REMOTE_QUALITY_TIMEOUT_FAILURE_KIND:
        job["error"] = f"{error_message} {REMOTE_QUALITY_TIMEOUT_EXHAUSTED_NOTE}"
    job.update(
        {
            "status": "needs_attention",
            "finished_at": now_iso,
            "retry_not_before": None,
            "waiting_reason": None,
            "terminal_reason": terminal_reason,
            # A computer that failed an episode's last attempt still cools down and counts toward blocking it,
            # so it does not go on to fail the next episode's last attempt too.
            "host_cooldown_until": (
                (now + timedelta(seconds=deps.encode_host_cooldown_seconds)).isoformat(timespec="seconds")
                if host_related and assigned_host
                else None
            ),
            "progress": _finalize_encode_job_progress(job, deps=deps, terminal_state="needs_attention"),
        }
    )
    _attach_failure_analysis_to_progress(job, failure_analysis)
    _attach_unknown_failure_detail(job, failure_kind, error_message)
    if failure_kind in OUTAGE_STOP_KINDS or is_stop_signal_exit(error_message):
        job["progress"] = {**object_dict(job.get("progress")), OUTAGE_CHECKED_AT_STOP_KEY: True}
    save_encode_job(connection, job)
    sync_encode_job_parent(connection, job, deps)
    connection.commit()


def _storage_outage_confirmed(config: MediaforceConfig, host: dict[str, Any]) -> bool:
    admission = controller_storage_admission(config, host)
    return bool(admission["issue"]) and bool(admission["checked"])


def _storage_outage_explains_failure(config: MediaforceConfig, failure_kind: str, host: dict[str, Any]) -> bool:
    return failure_kind in STORAGE_FAILURE_KINDS_NEEDING_EVIDENCE and _storage_outage_confirmed(config, host)


def _storage_stop_kind_for_stop_signal(
        config: MediaforceConfig, failure_kind: str, error_message: str, host: dict[str, Any],
) -> str:
    if failure_kind == "unknown" and is_stop_signal_exit(error_message) and _storage_outage_confirmed(config, host):
        return "storage_io"
    return failure_kind


def _outage_may_have_stranded(job: Mapping[str, Any]) -> bool:
    progress = object_dict(job.get("progress"))
    if progress.get(OUTAGE_CHECKED_AT_STOP_KEY):
        return False
    return job.get("last_failure_kind") in OUTAGE_STOP_KINDS or is_stop_signal_exit(str(progress.get("failure_detail") or ""))


def _release_jobs_stranded_by_an_outage(connection: DBClient, deps: EncodeQueueRuntimeDeps) -> None:
    rows = connection.execute(
        select(encode_jobs.c.job_id)
        .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
        .where(encode_jobs.c.status == "needs_attention")
        .where(encode_jobs.c.last_failure_kind.in_(OUTAGE_STOP_KINDS | {"unknown"}))
    ).mappings().fetchall()
    for row in rows:
        job = load_encode_job(connection, str(row["job_id"]))
        if job is None or not _outage_may_have_stranded(job):
            continue
        snapshot = stable_json_hash(job)
        _requeue_restart_stopped_job(job, deps)
        _save_swept_job(connection, job, snapshot, deps)


STOPPED_HOLD_CHECK_INTERVAL = timedelta(minutes=1)


def _release_stopped_holds_whose_run_ended(
        connection: DBClient, config: MediaforceConfig, deps: EncodeQueueRuntimeDeps, now: datetime,
) -> None:
    rows = connection.execute(
        select(encode_jobs.c.job_id)
        .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
        .where(encode_jobs.c.status == "stopped")
        .where(encode_jobs.c.last_failure_kind == CONTAINMENT_UNPROVEN_FAILURE_KIND)
    ).mappings().fetchall()
    for row in rows:
        job = load_encode_job(connection, str(row["job_id"]))
        if job is None:
            continue
        progress = object_dict(job.get("progress"))
        context = object_dict(progress.get(QUALITY_CONTAINMENT_PROGRESS_KEY))
        checked_at = deps.parse_iso(context.get("checked_at"))
        if not _stopped_hold_is_rechecked(job) or (checked_at is not None and now - checked_at < STOPPED_HOLD_CHECK_INTERVAL):
            continue
        snapshot = stable_json_hash(job)
        connection.commit()
        try:
            _show_quality_run_ended(config, job, _encode_job_estimate_items(job, manifest_items_cache={}, strict_indexes=True))
        except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError, subprocess.SubprocessError):
            progress[QUALITY_CONTAINMENT_PROGRESS_KEY] = {**context, "checked_at": now.isoformat(timespec="seconds")}
            job["progress"] = progress
        else:
            progress.pop(QUALITY_CONTAINMENT_PROGRESS_KEY, None)
            job.update({"progress": progress, "last_failure_kind": None,
                        "error": "Encode queue job was stopped; its remote processes have ended."})
            if job.get("terminal_reason") == STARTS_OVER_TERMINAL_REASON:
                _start_over(job, deps)
        _save_swept_job(connection, job, snapshot, deps)


def _stopped_hold_is_rechecked(job: Mapping[str, Any]) -> bool:
    return bool(object_dict(object_dict(job.get("progress")).get(QUALITY_CONTAINMENT_PROGRESS_KEY)).get("scoped_temp_dir"))


def _check_held_quality_runs_again(connection: DBClient, config: MediaforceConfig, deps: EncodeQueueRuntimeDeps) -> None:
    rows = connection.execute(
        select(encode_jobs.c.job_id)
        .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
        .where(encode_jobs.c.status == "needs_attention")
        .where(encode_jobs.c.last_failure_kind == CONTAINMENT_UNPROVEN_FAILURE_KIND)
    ).mappings().fetchall()
    for row in rows:
        job = load_encode_job(connection, str(row["job_id"]))
        if job is None or not _held_quality_run_can_be_checked(connection, config, job, deps):
            continue
        snapshot = stable_json_hash(job)
        _wait_to_check_held_quality_run(job, deps)
        _save_swept_job(connection, job, snapshot, deps)


def _held_quality_run_can_be_checked(
        connection: DBClient, config: MediaforceConfig, job: Mapping[str, Any], deps: EncodeQueueRuntimeDeps,
) -> bool:
    context = object_dict(object_dict(job.get("progress")).get(QUALITY_CONTAINMENT_PROGRESS_KEY))
    if (context.get("asked_at") or int_value(job.get("attempt_count")) >= deps.encode_job_max_attempts
            or CONTAINMENT_UNPROVEN_OWNER_STEP not in str(context.get("timeout_message") or job.get("error") or "")):
        return False
    try:
        _unconfirmed_run_computer(config, job)
    except RuntimeError:
        return False
    return not _a_later_run_may_have_the_file(connection, job)


def _a_later_run_may_have_the_file(connection: DBClient, job: Mapping[str, Any]) -> bool:
    held_ids = {item.library_item_id for item in encode_run_manifest_files(job, strict_indexes=True)}
    if not held_ids or min(held_ids) <= 0 or not job.get("created_at"):
        return True
    later_runs = connection.execute(
        select(encode_jobs.c.manifest_path, encode_jobs.c.manifest_indexes_json, encode_jobs.c.job_kind)
        .where(encode_jobs.c.created_at >= job.get("created_at"))
        .where(encode_jobs.c.job_id.not_in([job["job_id"], job.get("parent_job_id") or job["job_id"]]))
    ).mappings().fetchall()
    for run in later_runs:
        files = encode_run_manifest_files(
            {**run, "manifest_indexes": json.loads(run["manifest_indexes_json"] or "null")}, strict_indexes=True,
        )
        if not files or held_ids & {item.library_item_id for item in files}:
            return True
    return False


def _wait_to_check_held_quality_run(job: dict[str, Any], deps: EncodeQueueRuntimeDeps) -> None:
    progress = object_dict(job.get("progress"))
    progress.pop("cleanup_deferrals", None)
    context = object_dict(progress.get(QUALITY_CONTAINMENT_PROGRESS_KEY))
    original = str(context.get("timeout_message") or job.get("error") or "")
    now_iso = deps.now_iso()
    ran_on = object_dict(job.get("last_host"))
    progress[QUALITY_CONTAINMENT_PROGRESS_KEY] = {
        "host_key": ran_on.get("key"), "endpoint": ran_on.get("host"),
        **context, "timeout_message": original, "checking_since": now_iso,
    }
    job.update({
        "status": "retry_backoff",
        "finished_at": None,
        "retry_not_before": now_iso,
        "waiting_reason": f"Checking that {_computer_label(object_dict(job.get('host')))} finished its earlier run of this file.",
        "terminal_reason": None,
        "error": original.replace(CONTAINMENT_UNPROVEN_OWNER_STEP, QUALITY_RUN_RECHECK_NOTE),
        "progress": progress,
    })


def _held_for_unproven_run(
        interruption: ProcessCancelledError, job: dict[str, Any],
) -> tuple[Exception, str, str] | None:
    unproven = interruption.unproven_remote_run
    if unproven is None:
        return None
    return unproven, _classify_encode_failure(unproven, job), quality_error_message(unproven)


def _hold_stopped_file_for_unproven_run(config: MediaforceConfig, job: dict[str, Any], unproven: Exception) -> None:
    job["last_failure_kind"] = CONTAINMENT_UNPROVEN_FAILURE_KIND
    job["error"] = quality_error_message(unproven)
    _record_quality_containment(
        config, job, failure_kind=CONTAINMENT_UNPROVEN_FAILURE_KIND, failure=unproven, error_message=job["error"],
    )


def _record_quality_containment(
        config: MediaforceConfig, job: dict[str, Any], *, failure_kind: str, failure: Exception | None, error_message: str,
) -> bool:
    """Save which timed-out quality run this attempt left unconfirmed; True when it can be checked later."""
    progress = object_dict(job.get("progress"))
    if failure is not None or failure_kind != CONTAINMENT_UNPROVEN_FAILURE_KIND:
        progress.pop(QUALITY_CONTAINMENT_PROGRESS_KEY, None)
    if (failure_kind != CONTAINMENT_UNPROVEN_FAILURE_KIND or not isinstance(failure, RemoteQualityTimeoutError)
            or failure.remote_process_contained):
        job["progress"] = progress
        return False
    context: dict[str, Any] = {
        "scoped_temp_dir": failure.scoped_temp_dir, "host_key": failure.host_key,
        "detail": failure.containment_detail, "timeout_message": error_message,
    }
    progress[QUALITY_CONTAINMENT_PROGRESS_KEY] = context
    job["progress"] = progress
    try:
        items = _encode_job_estimate_items(job, manifest_items_cache={}, strict_indexes=True)
        if failure.scoped_temp_dir is not None:
            context["receipt"] = _remote_cleanup_receipt(config, job, items, quality_scope=failure.scoped_temp_dir)
        _quality_containment_scope(config, job, items)
    except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError) as exc:
        context["unavailable"] = str(exc)[-2000:]
        return False
    return True


def _attach_unknown_failure_detail(job: dict[str, Any], failure_kind: str, error_message: str) -> None:
    if failure_kind != "unknown":
        return
    progress = object_dict(job.get("progress"))
    progress["failure_detail"] = error_message[-UNKNOWN_FAILURE_DETAIL_MAX_CHARS:]
    job["progress"] = progress


def _encode_failure_analysis(
        job: dict[str, Any],
        *,
        failure_kind: str,
        error_message: str,
) -> dict[str, Any] | None:
    if failure_kind != "deterministic":
        return None
    manifest_path = Path(str(job.get("manifest_path") or "").strip())
    if not manifest_path.exists():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    manifest_items = [object_dict(item) for item in object_list(manifest.get("items"))]
    indexes = _manifest_indexes_for_job(job, manifest_items)
    if not indexes:
        return None
    # A speculative output can miss its final size and the fresh baseline search that follows can then
    # measure every setting between two quality-safe ones. That newer measurement is a one-file size
    # question, so it leads over the miss instead of asking for a fresh goal and sample.
    final_size_analysis = (
        None if QUALITY_SAFE_BRACKET_MISS_RE.search(error_message) else _final_size_failure_analysis(error_message)
    )
    valid_indexes = [index for index in indexes if 0 <= index < len(manifest_items)]
    if final_size_analysis is not None:
        if len(valid_indexes) != 1:
            return {
                **final_size_analysis,
                "manifest_indexes": valid_indexes,
                "summary": f"At least one file didn't come out at the size you approved. {NEW_SIZE_GOAL_NEXT_STEP}",
            }
        index = valid_indexes[0]
        item = manifest_items[index]
        final_size_analysis.update(
            {
                "manifest_index": index,
                "manifest_indexes": [index],
                "item_rel_path": str(item.get("rel_path") or item.get("source_path") or ""),
            }
        )
        return _aggregate_quality_failure_analysis(indexes, [final_size_analysis])
    file_goal = item_output_size_goal(manifest_items[valid_indexes[0]]) if len(valid_indexes) == 1 else {}
    floor_analysis = _quality_floor_conflict_analysis(error_message, file_goal) or _quality_safe_bracket_miss_analysis(error_message)
    if floor_analysis is not None:
        if len(valid_indexes) != 1:
            return None
        index = valid_indexes[0]
        item = manifest_items[index]
        floor_analysis.update(
            {
                "manifest_index": index,
                "manifest_indexes": [index],
                "item_rel_path": str(item.get("rel_path") or item.get("source_path") or ""),
            }
        )
        return {**floor_analysis, "item_analyses": [dict(floor_analysis)]}
    item_analyses: list[dict[str, Any]] = []
    for index in indexes:
        if index < 0 or index >= len(manifest_items):
            continue
        item = manifest_items[index]
        video_policy = object_dict(object_dict(item.get("resolved_policy")).get("video"))
        source_cap_video_percent = float_value(
            object_dict(object_dict(item.get("stream_budget_ledger")).get("source_relative_cap")).get(
                "video_cap_percent"
            )
        ) or None
        item_analysis = analyze_quality_policy_failure(
            error_message,
            video_policy,
            max_encoded_percent_override=source_cap_video_percent,
        )
        if not item_analysis:
            continue
        item_analysis["manifest_index"] = index
        item_analysis["manifest_indexes"] = [index]
        item_analysis["item_rel_path"] = str(item.get("rel_path") or item.get("source_path") or "")
        item_analyses.append(item_analysis)
    if not item_analyses:
        return None
    return _aggregate_quality_failure_analysis(indexes, item_analyses)


def _final_size_failure_analysis(error_message: str) -> dict[str, Any] | None:
    match = FINAL_SIZE_MISS_RE.search(error_message)
    if match is None:
        return None
    status = match.group("status")
    actual = _optional_int(match.group("actual"))
    target = _optional_int(match.group("target"))
    lower = _optional_int(match.group("lower"))
    upper = _optional_int(match.group("upper"))
    summary = f"{final_size_miss_sentence(status)} {NEW_SIZE_GOAL_NEXT_STEP}"
    return {
        "kind": "final_size_target_miss",
        "retry_strategy": "fresh_goal_required",
        "auto_retry_allowed": False,
        "status": status,
        "target_size_verification": {
            "status": status,
            "passed": False,
            "actual_output_bytes": actual,
            "target_size_bytes": target,
            "lower_bound_bytes": lower,
            "upper_bound_bytes": upper,
        },
        "summary": summary,
    }


def _quality_floor_conflict_analysis(error_message: str, file_goal: dict[str, Any]) -> dict[str, Any] | None:
    """The search measured that every size inside the goal breaks the quality floor.

    The intent contract lets that measurement authorize a bounded, item-local size exception, so the
    item retries at the smallest quality-safe size instead of waiting for an operator.
    """
    match = QUALITY_FLOOR_CONFLICT_RE.search(error_message)
    if match is None:
        return None
    target = int(match.group("target"))
    best = int(match.group("best"))
    if target <= 0 or best <= target:
        return None
    extra = int_value(file_goal.get("normalized_track_extra_bytes")) if file_goal.get("mode") == "normalized" else 0
    within_bound = best - extra <= (target - extra) * QUALITY_FLOOR_EXCEPTION_MAX_GROWTH
    return {
        "kind": "quality_floor_size_conflict",
        "reason": match.group("reason"),
        "retry_strategy": "auto_raise_target" if within_bound else "needs_operator_approval",
        "auto_retry_allowed": within_bound,
        "target_size_bytes": target,
        "proposed_target_size_bytes": best,
        "summary": (
            "Every size inside the goal broke the quality floor, so this item retries at the smallest "
            "quality-safe size as a recorded item-local exception."
            if within_bound
            else (
                "Keeping the picture quality needs a much bigger file than the size goal allows. "
                "Allow that size for this file, or keep the original."
            )
        ),
    }


def _quality_safe_bracket_miss_analysis(error_message: str) -> dict[str, Any] | None:
    """The search measured every setting between two quality-safe results and none fits the goal.

    Neither result breaks the quality floor, so nothing authorizes a larger file automatically: the
    file asks the owner the one-file size question, proposing the closest quality-safe size above
    the goal. A no keeps the original, as it does for any size question.
    """
    match = QUALITY_SAFE_BRACKET_MISS_RE.search(error_message)
    if match is None:
        return None
    target = int(match.group("target"))
    larger = int(match.group("larger"))
    if target <= 0 or larger <= target:
        return None
    return {
        "kind": "quality_floor_size_conflict",
        "reason": match.group("reason"),
        "retry_strategy": "needs_operator_approval",
        "auto_retry_allowed": False,
        "target_size_bytes": target,
        "proposed_target_size_bytes": larger,
        "smaller_quality_safe_bytes": int(match.group("smaller")),
        "summary": (
            "No setting fits the size goal while keeping the picture quality: one is a little bigger, "
            "the next a little smaller than the goal allows. Allow the bigger size for this file, "
            "or keep the original."
        ),
    }


def _optional_int(value: str) -> int | None:
    return int(value) if value != "None" else None


def _aggregate_quality_failure_analysis(
        indexes: list[int],
        item_analyses: list[dict[str, Any]],
) -> dict[str, Any]:
    selected_indexes = {index for index in indexes if index >= 0}
    analyzed_indexes = {
        int_value(item.get("manifest_index"))
        for item in item_analyses
        if int_value(item.get("manifest_index")) >= 0
    }
    all_selected_analyzed = selected_indexes == analyzed_indexes
    final_size_analyses = [
        item for item in item_analyses if str(item.get("kind") or "") == "final_size_target_miss"
    ]
    if final_size_analyses:
        analysis = dict(final_size_analyses[0])
        all_analyses_are_final_size = len(final_size_analyses) == len(item_analyses)
        if len(final_size_analyses) == 1 and all_selected_analyzed and all_analyses_are_final_size:
            summary = str(analysis.get("summary") or "").strip()
        elif all_selected_analyzed and all_analyses_are_final_size:
            summary = (
                f"{len(final_size_analyses)} files didn't come out at the size you approved. {NEW_SIZE_GOAL_NEXT_STEP}"
            )
        else:
            summary = f"At least one file didn't come out at the size you approved. {NEW_SIZE_GOAL_NEXT_STEP}"
        analysis.update(
            {
                "manifest_indexes": indexes,
                "item_analyses": item_analyses,
                "auto_retry_allowed": False,
                "retry_strategy": "fresh_goal_required",
                "summary": summary,
            }
        )
        return analysis
    if len(item_analyses) == 1:
        analysis = dict(item_analyses[0])
        analysis["manifest_indexes"] = indexes
        analysis["item_analyses"] = item_analyses
        if not all_selected_analyzed:
            analysis["auto_retry_allowed"] = False
            analysis["retry_strategy"] = "needs_operator_approval"
            analysis["summary"] = _partly_measured_summary(len(item_analyses), len(selected_indexes))
        return analysis
    all_auto_retry = all(
        bool(item.get("auto_retry_allowed"))
        and str(item.get("retry_strategy") or "") == "auto_adjust_cap"
        and int_value(item.get("proposed_max_encoded_percent")) > 0
        for item in item_analyses
    ) and all_selected_analyzed
    proposed_caps = [
        int_value(item.get("proposed_max_encoded_percent"))
        for item in item_analyses
        if int_value(item.get("proposed_max_encoded_percent")) > 0
    ]
    first = dict(item_analyses[0])
    first.update(
        {
            "manifest_indexes": indexes,
            "item_analyses": item_analyses,
            "auto_retry_allowed": all_auto_retry,
            "retry_strategy": "auto_adjust_cap" if all_auto_retry else "needs_operator_approval",
            "proposed_max_encoded_percent": max(proposed_caps) if proposed_caps else None,
            "summary": (
                f"Mediaforce measured all {len(item_analyses)} files and will try them again with a slightly "
                "bigger size limit."
                if all_auto_retry
                else _partly_measured_summary(len(item_analyses), len(selected_indexes))
            ),
        }
    )
    return first


def _partly_measured_summary(measured_count: int, selected_count: int) -> str:
    return (
        f"Mediaforce measured {measured_count} of {selected_count} files, "
        "so they need your OK before they try again."
    )


def _apply_auto_quality_policy_retry(job: dict[str, Any], analysis: dict[str, Any] | None) -> bool:
    if not analysis or not bool(analysis.get("auto_retry_allowed")):
        return False
    if str(analysis.get("retry_strategy") or "") == "auto_raise_target":
        return apply_quality_floor_size_exception(job, analysis)
    if str(analysis.get("retry_strategy") or "") != "auto_adjust_cap":
        return False
    manifest_path = Path(str(job.get("manifest_path") or "").strip())
    if not manifest_path.exists():
        return False
    with _locked_manifest_file(manifest_path):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        manifest_items = [object_dict(item) for item in object_list(manifest.get("items"))]
        cap_by_index = _quality_policy_retry_caps_by_index(job, analysis, manifest_items)
        if not cap_by_index:
            return False
        analysis_by_index = {
            int_value(item_analysis.get("manifest_index")): item_analysis
            for item_analysis in (object_dict(value) for value in object_list(analysis.get("item_analyses")))
            if "manifest_index" in item_analysis and int_value(item_analysis.get("manifest_index")) >= 0
        }
        authorized_updates: list[tuple[int, dict[str, Any], dict[str, Any], dict[str, Any]]] = []
        for index, proposed_cap in cap_by_index.items():
            if index < 0 or index >= len(manifest_items):
                continue
            item = manifest_items[index]
            policy = object_dict(item.get("resolved_policy"))
            video_policy = dict(object_dict(policy.get("video")))
            current_cap = int_value(video_policy.get("max_encoded_percent"))
            if proposed_cap <= current_cap:
                continue
            item_analysis = analysis_by_index.get(index, analysis)
            authorization = _quality_policy_cap_authorization(
                job,
                item,
                policy=policy,
                current_cap=current_cap,
                proposed_cap=proposed_cap,
                analysis=item_analysis,
            )
            if authorization is None:
                _mark_quality_policy_retry_unauthorized(
                    analysis,
                    item_analysis,
                    reason_code="compression_authorization_unavailable",
                )
                return False
            evidence_payload, decision_payload = authorization
            if (
                    str(decision_payload.get("outcome") or "") != "authorized"
                    or str(decision_payload.get("escalation_scope") or "") != "item"
            ):
                item_analysis["compression_evidence"] = evidence_payload
                item_analysis["compression_authorization"] = decision_payload
                _mark_quality_policy_retry_unauthorized(
                    analysis,
                    item_analysis,
                    reason_code=str(decision_payload.get("reason_code") or "compression_authorization_denied"),
                )
                return False
            authorized_updates.append((index, item, evidence_payload, decision_payload))
        if not authorized_updates:
            return False
        for index, item, evidence_payload, decision_payload in authorized_updates:
            policy = object_dict(item.get("resolved_policy"))
            video_policy = dict(object_dict(policy.get("video")))
            proposed_cap = cap_by_index[index]
            item.setdefault("size_search_base_policy", stable_policy_hash(policy))
            item.pop("size_search_computers", None)
            video_policy["max_encoded_percent"] = proposed_cap
            policy["video"] = video_policy
            item["resolved_policy"] = policy
            item["compression_escalation"] = {
                "schema_version": 1,
                "scope": "item",
                "evidence": evidence_payload,
                "decision": decision_payload,
            }
            try:
                item["stream_budget_ledger"] = resolve_stream_budget_ledger(
                    item,
                    output_container=str(item.get("output_container") or "") or None,
                    prefer_persisted=False,
                ).to_payload()
            except (TypeError, ValueError):
                return False
            manifest["items"][index] = item
        try:
            _write_manifest(manifest_path, manifest)
        except OSError:
            return False
    return True


def apply_quality_floor_size_exception(
        job: dict[str, Any],
        analysis: dict[str, Any],
        *,
        owner_approved: bool = False,
) -> bool:
    """Record an item-local size exception at the smallest quality-safe size.

    A measured floor violation is evidence on its own. Within the automatic allowance it
    authorizes the exception alone; beyond it the owner's yes is recorded as a second piece of
    evidence, and the saved compression goal still has to authorize a larger result. When the
    search instead found quality-safe sizes on both sides of the goal, no floor was violated, so
    the owner's yes is the only evidence and nothing is recorded without it.
    """
    index = int_value(analysis.get("manifest_index"))
    proposed_bytes = int_value(analysis.get("proposed_target_size_bytes"))
    current_bytes = int_value(analysis.get("target_size_bytes"))
    manifest_path = Path(str(job.get("manifest_path") or "").strip())
    exploring_larger = analysis.get("reason") == NO_QUALITY_SAFE_CANDIDATE
    floor_violated = not exploring_larger and analysis.get("reason") != QUALITY_SAFE_BRACKET_MISS_REASON
    if index < 0 or proposed_bytes <= current_bytes or not manifest_path.exists():
        return False
    if not floor_violated and not owner_approved:
        return False
    evidence_kind: CompressionEvidenceKind = (
        "measured_quality_floor_violation" if floor_violated else "operator_override"
    )
    with _locked_manifest_file(manifest_path):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        manifest_items = [object_dict(item) for item in object_list(manifest.get("items"))]
        if index >= len(manifest_items):
            return False
        item = manifest_items[index]
        policy = object_dict(item.get("resolved_policy"))
        video_policy = dict(object_dict(policy.get("video")))
        intent = compression_intent_from_item(item)
        source_id = stable_source_id(item)
        policy_hash = stable_policy_hash(policy)
        job_id = str(job.get("id") or job.get("job_id") or "").strip() or None
        evidence_identity = {
            "kind": evidence_kind,
            "source_id": source_id,
            "policy_hash": policy_hash,
            "intent_id": intent.semantic_id,
            "job_id": job_id,
            "reason": str(analysis.get("reason") or ""),
            "target_size_bytes": current_bytes,
            "proposed_target_size_bytes": proposed_bytes,
        }
        evidence = CompressionEvidenceRef(
            kind=evidence_kind,
            evidence_id=f"ce1_{stable_json_hash(evidence_identity)[:32]}",
            intent_id=intent.semantic_id,
            observed_bytes=None if exploring_larger else proposed_bytes,
            source_id=source_id,
            policy_hash=policy_hash,
            job_id=job_id,
        )
        evidence_refs = [evidence]
        if owner_approved and floor_violated:
            evidence_refs.append(
                CompressionEvidenceRef(
                    kind="operator_override",
                    evidence_id=f"ce1_{stable_json_hash({**evidence_identity, 'kind': 'operator_override'})[:32]}",
                    intent_id=intent.semantic_id,
                    observed_bytes=proposed_bytes,
                    source_id=source_id,
                    policy_hash=policy_hash,
                    job_id=job_id,
                )
            )
        decision = authorize_compression_change(
            intent,
            authoritative_anchor_bytes=current_bytes,
            candidate_bytes=proposed_bytes,
            evidence=tuple(evidence_refs),
            source_id=source_id,
            policy_hash=policy_hash,
            job_id=job_id,
        )
        evidence_payload, decision_payload = evidence.to_payload(), decision.to_payload()
        if owner_approved:
            evidence_payload = {
                **evidence_payload,
                "owner_approval": evidence_refs[-1].to_payload(),
            }
        analysis["compression_evidence"] = evidence_payload
        analysis["compression_authorization"] = decision_payload
        if decision.outcome != "authorized" or decision.escalation_scope != "item":
            analysis["auto_retry_allowed"] = False
            analysis["retry_strategy"] = "needs_operator_approval"
            analysis["compression_authorization_reason"] = decision.reason_code
            analysis["summary"] = (
                (
                    "Keeping the picture quality needs a bigger file than the size goal allows, and your size "
                    "goal doesn't let Mediaforce go bigger on its own. Take a look before it tries again."
                )
                if floor_violated
                else (
                    "No setting fits the size goal while keeping the picture quality, and your size goal doesn't "
                    "let Mediaforce go bigger on its own. Take a look before it tries again."
                )
            )
            return False
        current_goal = size_goal_from_policy(video_policy)
        exception_goal = SizeGoalIntent(
            mode="absolute",
            value_bytes=proposed_bytes,
            reference_runtime_seconds=None,
            sample_projection_tolerance_percent=current_goal.sample_projection_tolerance_percent,
            final_output_tolerance_percent=current_goal.final_output_tolerance_percent,
            source="quality_floor_exception",
        )
        runtime_seconds = float_value(item.get("duration_seconds")) or None
        video_policy.update(exception_goal.policy_fragment(item_runtime_seconds=runtime_seconds)["video"])
        item.setdefault("size_search_base_policy", policy_hash)
        item.pop("size_search_computers", None)
        if exploring_larger:
            video_policy["min_crf"] = 0
        policy["video"] = video_policy
        item["resolved_policy"] = policy
        item["compression_escalation"] = {
            "schema_version": 1,
            "scope": "item",
            "evidence": evidence_payload,
            "decision": decision_payload,
        }
        try:
            item["stream_budget_ledger"] = resolve_stream_budget_ledger(
                item,
                output_container=str(item.get("output_container") or "") or None,
                prefer_persisted=False,
            ).to_payload()
        except (TypeError, ValueError):
            return False
        manifest["items"][index] = item
        try:
            _write_manifest(manifest_path, manifest)
        except OSError:
            return False
    return True


def _quality_policy_cap_authorization(
        job: dict[str, Any],
        item: dict[str, Any],
        *,
        policy: dict[str, Any],
        current_cap: int,
        proposed_cap: int,
        analysis: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    analysis_kind = str(analysis.get("kind") or "").strip()
    if analysis_kind != "size_cap_too_strict":
        return None
    evidence_kind = "measured_item_variance"
    intent = compression_intent_from_item(item)
    source_size_bytes = int_value(item.get("source_size_bytes", item.get("size_bytes")))
    if source_size_bytes <= 0 or current_cap <= 0 or proposed_cap <= current_cap:
        return None
    source_id = stable_source_id(item)
    policy_hash = stable_policy_hash(policy)
    job_id = str(job.get("id") or job.get("job_id") or "").strip() or None
    current_cap_bytes = round(source_size_bytes * current_cap / 100.0)
    proposed_cap_bytes = round(source_size_bytes * proposed_cap / 100.0)
    evidence_identity = {
        "kind": evidence_kind,
        "source_id": source_id,
        "policy_hash": policy_hash,
        "intent_id": intent.semantic_id,
        "job_id": job_id,
        "current_cap": current_cap,
        "proposed_cap": proposed_cap,
        "analysis_kind": analysis_kind,
        "best_candidate": object_dict(analysis.get("best_candidate")),
    }
    evidence = CompressionEvidenceRef(
        kind=evidence_kind,
        evidence_id=f"ce1_{stable_json_hash(evidence_identity)[:32]}",
        intent_id=intent.semantic_id,
        observed_bytes=proposed_cap_bytes,
        source_id=source_id,
        policy_hash=policy_hash,
        job_id=job_id,
    )
    decision = authorize_compression_change(
        intent,
        authoritative_anchor_bytes=current_cap_bytes,
        candidate_bytes=proposed_cap_bytes,
        evidence=(evidence,),
        source_id=source_id,
        policy_hash=policy_hash,
        job_id=job_id,
    )
    return evidence.to_payload(), decision.to_payload()


def _mark_quality_policy_retry_unauthorized(
        aggregate_analysis: dict[str, Any],
        item_analysis: dict[str, Any],
        *,
        reason_code: str,
) -> None:
    item_analysis["auto_retry_allowed"] = False
    item_analysis["retry_strategy"] = "needs_operator_approval"
    item_analysis["compression_authorization_reason"] = reason_code
    aggregate_analysis["auto_retry_allowed"] = False
    aggregate_analysis["retry_strategy"] = "needs_operator_approval"
    aggregate_analysis["compression_authorization_reason"] = reason_code
    aggregate_analysis["summary"] = (
        "A slightly bigger size limit for this file should work, but your size goal doesn't let Mediaforce "
        "change it on its own. Take a look before it tries again."
    )


def _quality_policy_retry_caps_by_index(
        job: dict[str, Any],
        analysis: dict[str, Any],
        manifest_items: list[dict[str, Any]],
) -> dict[int, int]:
    item_analyses = [object_dict(item) for item in object_list(analysis.get("item_analyses"))]
    if item_analyses:
        caps: dict[int, int] = {}
        expected_indexes = {index for index in object_list(analysis.get("manifest_indexes")) if isinstance(index, int)}
        for item_analysis in item_analyses:
            if not bool(item_analysis.get("auto_retry_allowed")):
                return {}
            if str(item_analysis.get("retry_strategy") or "") != "auto_adjust_cap":
                return {}
            index = int_value(item_analysis.get("manifest_index"))
            proposed_cap = int_value(item_analysis.get("proposed_max_encoded_percent"))
            if index < 0 or proposed_cap <= 0:
                return {}
            caps[index] = proposed_cap
        if expected_indexes and set(caps) != expected_indexes:
            return {}
        return caps

    indexes = [index for index in object_list(analysis.get("manifest_indexes")) if isinstance(index, int)]
    if not indexes:
        indexes = _manifest_indexes_for_job(job, manifest_items)
    if len(indexes) != 1:
        return {}
    proposed_cap = int_value(analysis.get("proposed_max_encoded_percent"))
    return {indexes[0]: proposed_cap} if proposed_cap > 0 else {}


def restore_manifest_item(manifest_path: Path, index: int, item: dict[str, Any]) -> None:
    """Put one manifest item back as it was, leaving every sibling's later updates in place."""
    with _locked_manifest_file(manifest_path):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["items"][index] = item
        _write_manifest(manifest_path, manifest)


def _write_manifest(manifest_path: Path, manifest: dict[str, Any]) -> None:
    """Replace the shared manifest whole, so a failed write never leaves siblings a truncated file."""
    temp_path = manifest_path.with_name(f".{manifest_path.name}.{os.getpid()}.tmp")
    try:
        temp_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        os.replace(temp_path, manifest_path)
    finally:
        temp_path.unlink(missing_ok=True)


@contextmanager
def _locked_manifest_file(manifest_path: Path, *, blocking: bool = True, suffix: str = ".lock") -> Iterator[None]:
    lock_path = manifest_path.with_suffix(f"{manifest_path.suffix}{suffix}")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


@contextmanager
def _locked_manifest_cleanup(manifest_path: Path) -> Iterator[None]:
    # A separate lane leaves short policy/manifest edits independent of remote I/O.
    with _locked_manifest_file(manifest_path, blocking=False, suffix=".cleanup.lock"):
        yield


def _attach_failure_analysis_to_progress(job: dict[str, Any], analysis: dict[str, Any] | None) -> None:
    if not analysis:
        return
    progress = object_dict(job.get("progress"))
    progress["failure_analysis"] = analysis
    job["progress"] = progress


def _controller_staging_access_issue(
        config: MediaforceConfig,
        host: dict[str, Any],
) -> str | None:
    recovery_issue = controller_storage_admission_issue(config, host)
    if recovery_issue:
        return recovery_issue
    staging_root = (
        config.staging_root
        if host_media_access_for_host(host) == "stream"
        else config.staging_root_for_host(host)
    ).expanduser()
    if finder_mount_roots_for_paths([staging_root]):
        # The recovery worker performs bounded identity and access checks for volumes.
        return None
    nearest_existing = staging_root
    try:
        probe = probe_media_path(nearest_existing)
        while not probe.exists_or_raise():
            parent = nearest_existing.parent
            if parent == nearest_existing:
                break
            nearest_existing = parent
            probe = probe_media_path(nearest_existing)
        accessible = (
            probe.is_dir
            and os.access(nearest_existing, os.W_OK | os.X_OK)
        )
    except OSError:
        accessible = False
    if accessible:
        return None
    return (
        f"Mediaforce cannot access {staging_root} on this computer. "
        "Mount the storage to continue."
    )


def available_encode_slots(
        host: dict[str, Any], *, start_command: Callable[[dict[str, Any]], str] = host_lifecycle_start_command,
) -> int:
    if "encode_queue" not in {str(capability).lower() for capability in host.get("capabilities") or []}:
        return 0
    if host.get("available"):
        if not host.get("probe_available", True):
            return 0
    elif object_list(host.get("issues")) or not (start_command(host) or host.get("storage_recovery_available")):
        return 0
    return max(0, int(host.get("max_parallel_encodes") or 1) - int(host.get("active_encode_count") or 0))


def select_encode_host(
        connection: DBClient | None,
        config: MediaforceConfig,
        job: dict[str, Any],
        deps: EncodeQueueRuntimeDeps,
        *,
        host_rows: list[dict[str, Any]] | None = None,
        now: datetime | None = None,
        window_rejected_seconds: dict[str, int] | None = None,
        host_rank: Callable[[dict[str, Any]], tuple[int, float, int, str]] | None = None,
        globally_blocked_hosts: dict[str, dict[str, Any]] | None = None,
        scratch_admission_issue: Callable[[dict[str, Any]], str | None] | None = None,
        scratch_admission_pending: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    library_key = _encode_job_library_key(job)
    current_time = now or datetime.now(tz=UTC)
    host_rows = sorted(
        host_rows if host_rows is not None else deps.host_runtime_rows(connection, config, now=current_time),
        key=lambda status: (-int(status["priority"]), str(status["label"])),
    )
    if library_key:
        host_rows = [host for host in host_rows if _host_allows_library(host, library_key)]
    tried = object_dict(object_dict(job.get("progress")).get("size_search_computers"))
    if tried:
        host_rows = [host for host in host_rows if untried_size_search_computer(host, tried)]
    bypass_schedule = bool(job.get("bypass_schedule"))

    def _schedule_open(host: dict[str, Any]) -> bool:
        return deps.scheduler_allows_encode_run(
            deps.schedule_profile_policy_for_host(config, host),
            bypass_schedule=bypass_schedule,
            now=current_time,
            host_payload=host,
        )

    candidates = [host for host in host_rows
                  if available_encode_slots(host, start_command=deps.host_lifecycle_start_command) and _schedule_open(host)]
    active_host_candidates = [host for host in candidates if host.get("available")]
    startable_host_candidates = [host for host in candidates if not host.get("available")]
    encode_capable_hosts = [
        host for host in host_rows if "encode_queue" in {str(capability).lower() for capability in host.get("capabilities") or []}
    ]
    if not encode_capable_hosts:
        return None, "waiting for an available computer"

    storage_issues: list[str] = []

    def _storage_ready(host: dict[str, Any]) -> bool:
        issue = _controller_staging_access_issue(config, host)
        if issue:
            storage_issues.append(issue)
            return False
        return True

    active_hosts = [host for host in active_host_candidates if _storage_ready(host)]
    startable_hosts = [host for host in startable_host_candidates if _storage_ready(host)]
    if not active_hosts and not startable_hosts and storage_issues:
        # Computers can use different storage; name each distinct problem, not only the first.
        return None, " ".join(dict.fromkeys(storage_issues))

    if globally_blocked_hosts is None:
        globally_blocked_hosts = _globally_backed_off_encode_hosts(connection, deps, now=current_time)
    blocked_host_tokens = {
        token
        for blocked_host in globally_blocked_hosts.values()
        for token in _host_identity_tokens(blocked_host)
    }
    if blocked_host_tokens:
        had_blocked_candidate = any(
            bool(_host_identity_tokens(host) & blocked_host_tokens)
            for host in active_hosts + startable_hosts
        )
        eligible_active_hosts = [
            host
            for host in active_hosts
            if not (_host_identity_tokens(host) & blocked_host_tokens)
        ]
        eligible_startable_hosts = [
            host
            for host in startable_hosts
            if not (_host_identity_tokens(host) & blocked_host_tokens)
        ]
        active_hosts = eligible_active_hosts
        startable_hosts = eligible_startable_hosts
        if active_hosts or startable_hosts:
            pass
        elif had_blocked_candidate:
            blocked_host_name = _blocked_host_wait_name(globally_blocked_hosts)
            return None, f"waiting for {blocked_host_name} to recover from repeated failures"

    if scratch_admission_issue is not None:
        scratch_issues: list[str] = []
        pending_check = scratch_admission_pending is not None and any(
            scratch_admission_pending(host) for host in active_hosts + startable_hosts
        )

        def scratch_ready(host: dict[str, Any]) -> bool:
            issue = scratch_admission_issue(host)
            if issue:
                scratch_issues.append(issue)
                return False
            return True

        active_hosts = [host for host in active_hosts if scratch_ready(host)]
        startable_hosts = [host for host in startable_hosts if scratch_ready(host)]
        if pending_check:
            # An active alternative can proceed; do not boot another computer while a check/start is pending.
            startable_hosts = []
        if not active_hosts and not startable_hosts and scratch_issues:
            return None, " ".join(dict.fromkeys(scratch_issues))

    cooldown_until = deps.parse_iso(job.get("host_cooldown_until"))
    last_host = object_dict(job.get("last_host"))
    blocked_tokens = _host_identity_tokens(last_host)
    if cooldown_until is not None and cooldown_until > current_time and blocked_tokens:
        active_hosts = [host for host in active_hosts if not (_host_identity_tokens(host) & blocked_tokens)]
        startable_hosts = [host for host in startable_hosts if not (_host_identity_tokens(host) & blocked_tokens)]
        if not active_hosts and not startable_hosts:
            host_name = str(last_host.get("label") or last_host.get("key") or "the last computer")
            return None, f"waiting for {host_name} to recover from repeated failures"

    rejected = window_rejected_seconds or {}
    for group in (active_hosts, startable_hosts):
        admitted = [host for host in group if _encode_duration_host_cache_key(host) not in rejected]
        if admitted:
            return object_dict(min(admitted, key=host_rank) if host_rank else admitted[0]), None
    busy_hosts = [
        host for host in encode_capable_hosts
        if int(host.get("active_encode_count") or 0) >= int(host.get("max_parallel_encodes") or 1)
    ]
    if active_hosts or startable_hosts:
        def runtime_seconds(host: dict[str, Any]) -> int:
            return rejected[_encode_duration_host_cache_key(host)]

        host = min(active_hosts + startable_hosts, key=runtime_seconds)
        runtime = _format_estimated_duration(runtime_seconds(host))
        reason = f"Estimated runtime {runtime} on {_blocked_host_display_name(host)}; {HOST_WINDOW_TOO_SHORT_REASON}."
        busy_reasons = [
            f"{_blocked_host_display_name(busy)} is busy." for busy in busy_hosts
            if _schedule_open(busy) and _encode_duration_host_cache_key(busy) not in rejected
        ]
        return None, " ".join([reason, *busy_reasons])
    if busy_hosts:
        return None, "waiting for a computer to finish its current work"
    if any(
            not deps.scheduler_allows_encode_run(
                deps.schedule_profile_policy_for_host(config, host),
                now=current_time,
                host_payload=host,
            )
            for host in encode_capable_hosts
    ):
        return None, COMPUTER_WORK_WINDOW_WAITING_REASON
    if library_key and encode_capable_hosts:
        return None, f"waiting for a computer allowed to compress {library_key}"
    return None, "waiting for an available computer"


def _globally_backed_off_encode_hosts(
        connection: DBClient | None,
        deps: EncodeQueueRuntimeDeps,
        *,
        now: datetime,
) -> dict[str, dict[str, Any]]:
    if connection is None:
        return {}
    return backed_off_encode_hosts(connection, parse_iso=deps.parse_iso, now=now)


def mark_host_cooldowns(
        host_rows: list[dict[str, Any]],
        connection: DBClient,
        *,
        parse_iso: Callable[[Any], datetime | None],
        now: datetime,
) -> list[dict[str, Any]]:
    """Each computer row says when the queue takes it back after repeated failures, or None.

    A computer cooling down and running nothing reads `cooldown`, not idle: it is held out on purpose.
    """
    blocked_hosts = list(backed_off_encode_hosts(connection, parse_iso=parse_iso, now=now).values())
    for row in host_rows:
        row_tokens = _host_identity_tokens({"key": row.get("key"), "host": row.get("host")})
        cooldown_until = max(
            (
                blocked["cooldown_until"]
                for blocked in blocked_hosts
                if _host_identity_tokens(blocked) & row_tokens
            ),
            default=None,
        )
        row["cooldown_until"] = cooldown_until.isoformat(timespec="seconds") if cooldown_until else None
        if cooldown_until is not None and not int_value(row.get("active_encode_count")):
            row["active_flag"] = "cooldown"
    return host_rows


def backed_off_encode_hosts(
        connection: DBClient,
        *,
        parse_iso: Callable[[Any], datetime | None],
        now: datetime,
) -> dict[str, dict[str, Any]]:
    """Computers the queue holds out after repeated failures, each with when it takes them back."""
    rows = connection.execute(
        select(
            encode_jobs.c.last_host_json,
            encode_jobs.c.host_cooldown_until,
            encode_jobs.c.last_failure_kind,
            encode_jobs.c.error,
            encode_jobs.c.attempt_count,
        )
        .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
        .where(encode_jobs.c.host_cooldown_until.is_not(None))
    ).mappings().fetchall()
    host_failures: list[dict[str, Any]] = []
    for row in rows:
        cooldown_until = parse_iso(row["host_cooldown_until"])
        if cooldown_until is None or cooldown_until <= now:
            continue
        host_payload = _load_quarantine_host_payload(row["last_host_json"])
        identity_tokens = _host_identity_tokens(host_payload)
        if not identity_tokens:
            continue
        failure_kind = str(row["last_failure_kind"] or "").strip()
        error_message = str(row["error"] or "")
        if failure_kind != "host_configuration" and not _encode_failure_retries_after_attempt_cap(
                failure_kind, error_message, host_payload,
        ):
            continue
        failure_state = _matching_host_failure_state(host_failures, identity_tokens)
        if failure_state is None:
            failure_state = {
                "count": 0,
                "cooldown_until": cooldown_until,
                "identity_tokens": sorted(identity_tokens),
                **host_payload,
                "label": str(host_payload.get("label") or host_payload.get("key") or host_payload.get("host") or "blocked host"),
            }
            host_failures.append(failure_state)
        else:
            merged_tokens = set(object_list(failure_state.get("identity_tokens"))) | identity_tokens
            failure_state["identity_tokens"] = sorted(merged_tokens)
            for key in ("key", "label", "host"):
                value = str(host_payload.get(key) or "").strip()
                if value and not str(failure_state.get(key) or "").strip():
                    failure_state[key] = value
        failure_state["count"] = int(failure_state["count"]) + 1
        failure_state["failure_streak"] = max(
            int(failure_state.get("failure_streak") or 0),
            int_value(host_payload.get("failure_streak")),
        )
        if cooldown_until > failure_state["cooldown_until"]:
            failure_state["cooldown_until"] = cooldown_until
    blocked_hosts = [
        payload
        for payload in host_failures
        if int(payload["count"]) >= ENCODE_HOST_BACKUP_FAILURE_THRESHOLD
        or int(payload.get("failure_streak") or 0) >= ENCODE_HOST_BACKUP_FAILURE_THRESHOLD
    ]
    blocked_hosts.sort(key=_blocked_host_sort_key)
    return {
        f"blocked-{index}": payload
        for index, payload in enumerate(blocked_hosts)
    }


def release_host_cooldowns(connection: DBClient, host: Mapping[str, Any]) -> int:
    """A computer that just passed an explicit readiness check takes work again at once.

    Its cooldowns and failure streak on every job are cleared, so neither the jobs it failed nor the
    global host block keep it out until the cooldown would have run out. Returns how many jobs changed.
    The jobs keep their `updated_at`: the computer changed, not the jobs, and an old failed job must not
    read as newer than the job that later finished its files.
    """
    identity = dict(host)
    if not _host_identity_tokens(identity):
        return 0
    rows = connection.execute(
        select(encode_jobs.c.job_id, encode_jobs.c.last_host_json, encode_jobs.c.host_cooldown_until)
        .where(encode_jobs.c.host_cooldown_until.is_not(None))
    ).mappings().fetchall()
    released = 0
    for row in rows:
        last_host = _load_quarantine_host_payload(row["last_host_json"])
        if not _host_identity_matches(last_host, identity):
            continue
        last_host.pop("failure_streak", None)
        # Only the cooldown that was read is released: a failure a worker records meanwhile stays.
        result = connection.execute(
            update(encode_jobs)
            .where(
                encode_jobs.c.job_id == row["job_id"],
                encode_jobs.c.host_cooldown_until == row["host_cooldown_until"],
                encode_jobs.c.last_host_json == row["last_host_json"],
            )
            .values(
                host_cooldown_until=None,
                last_host_json=json.dumps(persisted_encode_host_payload(last_host), sort_keys=True),
            )
        )
        released += result.rowcount
    return released


def _encode_failure_last_host_payload(
        assigned_host: dict[str, Any],
        *,
        previous_last_host: dict[str, Any],
        host_related: bool,
) -> dict[str, Any]:
    if not assigned_host:
        return {}
    payload = dict(assigned_host)
    if not host_related:
        payload.pop("failure_streak", None)
        return payload
    previous_streak = int_value(previous_last_host.get("failure_streak"))
    if _host_identity_matches(assigned_host, previous_last_host):
        payload = {**previous_last_host, **payload, "failure_streak": previous_streak + 1}
    else:
        payload["failure_streak"] = 1
    return payload


def _host_identity_tokens(host: dict[str, Any]) -> set[str]:
    tokens: set[str] = set()
    for value in object_list(host.get("identity_tokens")):
        token = str(value or "").strip()
        if token:
            tokens.add(token)
    for key in ("key", "host"):
        value = str(host.get(key) or "").strip()
        if value:
            tokens.add(value)
    return tokens


def _host_identity_matches(left: dict[str, Any], right: dict[str, Any]) -> bool:
    left_tokens = _host_identity_tokens(left)
    right_tokens = _host_identity_tokens(right)
    return bool(left_tokens and right_tokens and left_tokens & right_tokens)


def _matching_host_failure_state(
        host_failures: list[dict[str, Any]],
        identity_tokens: set[str],
) -> dict[str, Any] | None:
    for payload in host_failures:
        if _host_identity_matches({"identity_tokens": sorted(identity_tokens)}, payload):
            return payload
    return None


def _load_quarantine_host_payload(raw_payload: Any) -> dict[str, Any]:
    try:
        return object_dict(json.loads(str(raw_payload or "{}")))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def _reset_host_failure_streak(job: dict[str, Any]) -> dict[str, Any]:
    payload = object_dict(job.get("host")) or object_dict(job.get("last_host"))
    if not payload:
        return {}
    reset_payload = dict(payload)
    reset_payload.pop("failure_streak", None)
    return reset_payload


def _blocked_host_sort_key(host_payload: dict[str, Any]) -> tuple[str, str, str]:
    cooldown_until = str(host_payload.get("cooldown_until") or "")
    identity_key = str(host_payload.get("key") or host_payload.get("host") or "")
    display_name = _blocked_host_display_name(host_payload)
    return cooldown_until, identity_key.lower(), display_name.lower()


def _blocked_host_display_name(host_payload: dict[str, Any]) -> str:
    return (
        str(host_payload.get("label") or "").strip()
        or str(host_payload.get("key") or "").strip()
        or str(host_payload.get("host") or "").strip()
        or "the blocked host"
    )


def _blocked_host_wait_name(blocked_hosts: dict[str, dict[str, Any]]) -> str:
    if not blocked_hosts:
        return "the blocked host"
    first_blocked = sorted(blocked_hosts.values(), key=_blocked_host_sort_key)[0]
    return _blocked_host_display_name(first_blocked)


def _encode_job_library_key(job: dict[str, Any]) -> str:
    prefix = str(job.get("prefix") or "").strip()
    if not prefix:
        return ""
    return prefix.split("/", 1)[0].strip().lower()


def _selected_encode_schedule_close_deadline(
        job: dict[str, Any],
        host_payload: dict[str, Any],
) -> str | None:
    if bool(job.get("bypass_schedule")):
        return None
    if host_payload.get("finish_current_file") and int_value(job.get("item_count")) == 1:
        return None
    deadline = parse_schedule_close_deadline(host_payload.get("schedule_closes_at"))
    return deadline.isoformat(timespec="seconds") if deadline is not None else None


def _encode_job_estimate_items(
        job: dict[str, Any],
        *,
        manifest_items_cache: dict[Path, list[dict[str, Any]] | None],
        strict_indexes: bool = False,
) -> list[dict[str, Any]]:
    manifest_path = Path(str(job.get("manifest_path") or "").strip())
    if manifest_path not in manifest_items_cache:
        try:
            manifest_stat = manifest_path.stat()
            cached_items = _cached_encode_estimate_manifest_items(
                str(manifest_path),
                manifest_stat.st_mtime_ns,
                manifest_stat.st_size,
            )
        except (OSError, json.JSONDecodeError):
            manifest_items_cache[manifest_path] = None
        else:
            manifest_items_cache[manifest_path] = list(cached_items)
    manifest_items = manifest_items_cache.get(manifest_path)
    if manifest_items is None:
        return []
    return [
        manifest_items[index]
        for index in encode_run_manifest_indexes(job, len(manifest_items), strict_indexes=strict_indexes)
        if 0 <= index < len(manifest_items)
    ]


KEPT_ORIGINAL_TERMINAL_REASON = "kept_original"


def _encode_reserve_items(
        connection: DBClient,
        items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    item_ids = {
        int_value(item.get("library_item_id"))
        for item in items
        if int_value(item.get("library_item_id")) > 0
    }
    rows_by_id: dict[int, Mapping[str, Any]] = {}
    if item_ids:
        rows = connection.execute(
            select(
                library_items.c.id,
                library_items.c.source_path,
                library_items.c.rel_path,
                library_items.c.media_root,
                library_items.c.size_bytes,
            ).where(library_items.c.id.in_(item_ids))
        ).mappings().fetchall()
        rows_by_id = {int(row["id"]): row for row in rows}

    enriched_items: list[dict[str, Any]] = []
    for item in items:
        payload = dict(item)
        row = rows_by_id.get(int_value(item.get("library_item_id")))
        if row is not None:
            for key in ("source_path", "rel_path", "media_root", "size_bytes"):
                if not payload.get(key) and row[key] is not None:
                    payload[key] = row[key]
        enriched_items.append(payload)
    return enriched_items


@dataclass(frozen=True, slots=True)
class _RunningEncodeReserveState:
    waiting_reason: str | None
    reserved_by_volume: dict[str, int]
    scratch_reserved_by_host: dict[str, int | None]


def _uses_staged_scratch(host: dict[str, Any]) -> bool:
    return (
        host_media_access_for_host(host) == "stream"
        and host_scratch_root(host) is not None
        and execution_mode_for_host(host) == "ssh"
    )


def _scratch_source_size(items: list[dict[str, Any]]) -> int | None:
    sizes = [int_value(item.get("source_size_bytes") or item.get("size_bytes")) for item in items]
    # A shard stages one file at a time; every member must have a measurable budget.
    return max(sizes) if sizes and all(size > 0 for size in sizes) else None


def _scratch_capacity_key(host: dict[str, Any]) -> str:
    return f"{_encode_duration_host_cache_key(host)}|{host_scratch_root(host)}|{host.get('start_command') or ''}"


def _scratch_space_wait_reason(name: str, required_bytes: int, free_bytes: int) -> str:
    needed_gib = (required_bytes + 1024 ** 3 - 1) // (1024 ** 3)
    return f"Waiting for scratch space on {name}: {needed_gib} GiB needed, {free_bytes // (1024 ** 3)} GiB free."


def _prepared_encode_host_rows(
        hosts: list[dict[str, Any]], prepared_hosts: dict[str, dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not prepared_hosts:
        return hosts
    rows: list[dict[str, Any]] = []
    for host in hosts:
        prepared = next((value for value in prepared_hosts.values() if _host_identity_matches(host, value)), None)
        if prepared is not None and not object_list(host.get("issues")):
            host = {**host, "available": True, "probe_available": True,
                    "scratch_admission_started": bool(prepared.get("scratch_admission_started"))}
        rows.append(host)
    return rows


def _launch_scratch_admission_task(
        config: MediaforceConfig, deps: EncodeQueueRuntimeDeps, host: dict[str, Any], *, prepare: bool = False,
        stop: bool = False,
) -> None:
    key = _scratch_capacity_key(host)

    def run_task() -> None:
        started = False
        try:
            if stop:
                if not _host_has_other_running_jobs(config, "", host):
                    deps.stop_encode_host_if_configured(config, host)
                with deps.scratch_admission_lock:
                    deps.scratch_ready_hosts.pop(key, None)
                return
            if prepare:
                started = bool(deps.ensure_encode_host_ready(config, host))
            idle_before = not _host_has_other_running_jobs(config, "", host)
            free_bytes = measure_scratch_free_bytes(host, run_remote_command, sweep_idle=idle_before)
            now = time.monotonic()
            sample = _ScratchAdmissionSnapshot(free_bytes, now + deps.encode_host_cooldown_seconds, now)
            idle_after = not _host_has_other_running_jobs(config, "", host)
            with deps.scratch_admission_lock:
                deps.scratch_capacity_samples[key] = sample
                if idle_before and idle_after:
                    deps.scratch_admission_history[key] = sample
                if prepare:
                    deps.scratch_ready_hosts[key] = {**host, "scratch_admission_started": started}
            if prepare:
                with open_db(config.paths.db_path) as connection:
                    state = load_queue_state(connection)
                if state.get("is_paused") or state.get("stop_requested"):
                    if started and not _host_has_other_running_jobs(config, "", host):
                        deps.stop_encode_host_if_configured(config, host)
                    with deps.scratch_admission_lock:
                        deps.scratch_ready_hosts.pop(key, None)
        except Exception:
            deps.logger.exception("Scratch admission check failed for computer %s", host.get("label") or host.get("key"))
            now = time.monotonic()
            failure = _ScratchAdmissionSnapshot(None, now + deps.encode_host_cooldown_seconds, now)
            with deps.scratch_admission_lock:
                deps.scratch_capacity_samples[key] = failure
                if prepare:
                    deps.scratch_admission_history[key] = failure
            if started and not _host_has_other_running_jobs(config, "", host):
                try:
                    deps.stop_encode_host_if_configured(config, host)
                except Exception:
                    deps.logger.exception("Could not stop computer after failed scratch preparation")
        finally:
            with deps.scratch_admission_lock:
                deps.scratch_admission_tasks.pop(key, None)
                deps.scratch_admission_task_hosts.pop(key, None)

    with deps.scratch_admission_lock:
        if prepare and any(_host_identity_matches(host, ready) for ready in deps.scratch_ready_hosts.values()):
            return
        if key in deps.scratch_admission_tasks or any(
                _host_identity_matches(host, task_host) for task_host in deps.scratch_admission_task_hosts.values()
        ):
            return
        task = threading.Thread(target=run_task, name="scratch-admission", daemon=True)
        deps.scratch_admission_tasks[key] = task
        deps.scratch_admission_task_hosts[key] = host
        task.start()


def _stop_unused_scratch_preparations(
        config: MediaforceConfig, deps: EncodeQueueRuntimeDeps,
        prepared_hosts: dict[str, dict[str, Any]] | None = None,
) -> None:
    with deps.scratch_admission_lock:
        ready_hosts = [(key, host) for key, host in deps.scratch_ready_hosts.items()
                       if prepared_hosts is None or prepared_hosts.get(key) is host]
    for key, host in ready_hosts:
        if not bool(host.get("scratch_admission_started")):
            with deps.scratch_admission_lock:
                if deps.scratch_ready_hosts.get(key) is host:
                    deps.scratch_ready_hosts.pop(key, None)
        elif not _host_has_other_running_jobs(config, "", host):
            _launch_scratch_admission_task(config, deps, host, stop=True)


def _running_encode_reserve_state(
        connection: DBClient,
        config: MediaforceConfig,
        *,
        manifest_items_cache: dict[Path, list[dict[str, Any]] | None],
        reserve_preflight: Any,
        capacity_cache: CapacityCache,
        exclude_calibration_job_id: str | None = None,
) -> _RunningEncodeReserveState:
    scratch_reserved_by_host = calibration_scratch_reservations(
        connection, config, exclude_job_id=exclude_calibration_job_id,
    )
    running_rows = connection.execute(
        select(encode_jobs.c.job_id)
        .where(encode_jobs.c.status == "running")
        .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
    ).mappings().fetchall()
    waiting_reason = None
    reserved_by_volume: dict[str, int] = {}
    for row in running_rows:
        running_job = load_encode_job(connection, str(row["job_id"]))
        if running_job is None:
            waiting_reason = waiting_reason or "Waiting to measure the current compression's free-space reserve. Mediaforce will check again."
            continue
        running_items = _encode_reserve_items(
            connection,
            _encode_job_estimate_items(running_job, manifest_items_cache=manifest_items_cache),
        )
        running_host = object_dict(running_job.get("host"))
        if _uses_staged_scratch(running_host):
            source_size = _scratch_source_size(running_items)
            for token in _host_identity_tokens(running_host):
                previous = scratch_reserved_by_host.get(token, 0)
                scratch_reserved_by_host[token] = (
                    previous + required_scratch_bytes(source_size)
                    if previous is not None and source_size is not None else None
                )
        if reserve_preflight is None:
            continue
        running_reserve = reserve_preflight(
            config,
            running_items,
            host=running_host,
            capacity_cache=capacity_cache,
        )
        requirements = getattr(running_reserve, "required_by_volume", {})
        if isinstance(requirements, dict):
            for volume_key, required_bytes in requirements.items():
                reserved_by_volume[str(volume_key)] = (
                    reserved_by_volume.get(str(volume_key), 0) + max(int_value(required_bytes), 0)
                )
        if not getattr(running_reserve, "measurable", True):
            waiting_reason = waiting_reason or running_reserve.waiting_reason or "Waiting for a measurable free-space reserve."
    return _RunningEncodeReserveState(
        waiting_reason,
        reserved_by_volume,
        scratch_reserved_by_host,
    )


def running_staged_scratch_reservations(
        connection: DBClient, config: MediaforceConfig, *, exclude_calibration_job_id: str | None = None,
) -> dict[str, int | None]:
    return _running_encode_reserve_state(
        connection, config, manifest_items_cache={}, reserve_preflight=None,
        capacity_cache={}, exclude_calibration_job_id=exclude_calibration_job_id,
    ).scratch_reserved_by_host


@lru_cache(maxsize=256)
def _cached_encode_estimate_manifest_items(
        manifest_path: str,
        _mtime_ns: int,
        _size_bytes: int,
) -> tuple[dict[str, Any], ...]:
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    return tuple(object_dict(item) for item in object_list(manifest.get("items")))


def _encode_duration_host_cache_key(host: dict[str, Any]) -> str:
    return "|".join(sorted(_host_identity_tokens(host))) or str(host.get("label") or "unknown")


def _encode_host_selection_key(job: dict[str, Any]) -> tuple[str, bool, str, str]:
    return (
        _encode_job_library_key(job),
        bool(job.get("bypass_schedule")),
        str(job.get("host_cooldown_until") or ""),
        json.dumps(object_dict(job.get("last_host")), sort_keys=True, separators=(",", ":")),
    )


def _impossible_encode_window_reason(
        config: MediaforceConfig,
        job: dict[str, Any],
        estimate_items: list[dict[str, Any]],
        host_rows: list[dict[str, Any]],
        duration_samples: tuple[EncodeDurationSample, ...],
        deps: EncodeQueueRuntimeDeps,
        *,
        now: datetime,
) -> str | None:
    library_key = _encode_job_library_key(job)
    encode_hosts = [
        host
        for host in host_rows
        if "encode_queue" in {str(capability).lower() for capability in host.get("capabilities") or []}
        and (not library_key or _host_allows_library(host, library_key))
    ]
    if not estimate_items or not encode_hosts:
        return None
    longest_window_seconds = -1.0
    longest_window_host = ""
    longest_window_estimate_seconds = 0
    for host in encode_hosts:
        estimate = estimate_encode_job_duration(estimate_items, host, duration_samples)
        policy = deps.schedule_profile_policy_for_host(config, host)
        max_window_seconds = deps.max_encode_schedule_window_seconds(
            policy,
            now=now,
            host_payload=host,
        )
        if max_window_seconds is None or estimate.total_seconds <= max_window_seconds:
            return None
        if max_window_seconds > longest_window_seconds:
            longest_window_seconds = max_window_seconds
            longest_window_host = _blocked_host_display_name(host)
            longest_window_estimate_seconds = estimate.total_seconds
    runtime = _format_estimated_duration(longest_window_estimate_seconds)
    window = _format_estimated_duration(longest_window_seconds)
    return (
        f"Estimated runtime {runtime} on {longest_window_host} is {HOST_WINDOW_IMPOSSIBLE_MARKER} "
        f"(longest {window}). Widen a computer's work window or intentionally bypass the work schedule."
    )


def _format_estimated_duration(seconds: float) -> str:
    total_minutes = max(5, int((max(seconds, 0.0) + 299) // 300) * 5)
    hours, minutes = divmod(total_minutes, 60)
    if hours and minutes:
        return f"about {hours}h {minutes}m"
    if hours:
        return f"about {hours}h"
    return f"about {minutes}m"


def _encode_duration_estimate_payload(estimate: EncodeDurationEstimate) -> dict[str, Any]:
    return {
        "total_seconds": estimate.total_seconds,
        "encode_seconds": estimate.encode_seconds,
        "quality_search_seconds": estimate.quality_search_seconds,
        "source_duration_seconds": estimate.source_duration_seconds,
        "host_sample_size": estimate.host_sample_size,
        "confidence": estimate.confidence,
    }


def _encode_best_fit_score(
        host: dict[str, Any],
        estimate: EncodeDurationEstimate | None,
        *,
        now: datetime,
        queue_position: int,
) -> tuple[int, float, int]:
    fit_tier, unused_window_seconds, _priority, _label = _encode_host_best_fit_score(
        host,
        estimate,
        now=now,
    )
    return fit_tier, unused_window_seconds, queue_position


def _encode_host_best_fit_score(
        host: dict[str, Any],
        estimate: EncodeDurationEstimate | None,
        *,
        now: datetime,
) -> tuple[int, float, int, str]:
    schedule_close = parse_schedule_close_deadline(host.get("schedule_closes_at"))
    priority = -int(host.get("priority") or 0)
    label = str(host.get("label") or host.get("key") or "")
    if estimate is None or schedule_close is None:
        return 1, float("inf"), priority, label
    remaining_seconds = max((schedule_close - now).total_seconds(), 0.0)
    return 0, max(remaining_seconds - estimate.total_seconds, 0.0), priority, label


def _host_allows_library(host: dict[str, Any], library_key: str) -> bool:
    allowed_libraries = host.get("allowed_libraries")
    if not isinstance(allowed_libraries, list) or not allowed_libraries:
        return True
    normalized_allowed = {str(value or "").strip().lower() for value in allowed_libraries if str(value or "").strip()}
    return library_key in normalized_allowed


def encode_job_heartbeat_loop(
        *,
        config_path: Path,
        job_id: str,
        worker_id: str,
        stop_event: threading.Event,
        process_controller: ManagedProcessController,
        deps: EncodeQueueRuntimeDeps,
) -> None:
    while not stop_event.wait(deps.encode_job_heartbeat_seconds):
        try:
            with open_db(deps.load_config(config_path).paths.db_path) as connection:
                # Read and write in one locked transaction: a writer that saved a row it read before
                # this heartbeat would otherwise put back the old lease, and the job would look silent.
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                job = load_encode_job(connection, job_id)
                status = str(job.get("status") or "") if job is not None else "missing"
                if job is None or status != "running":
                    if not stop_event.is_set():
                        deps.logger.warning("Encode job heartbeat for %s ended: job is %s.", job_id, status)
                    return
                if str(job.get("worker_id") or "") != worker_id:
                    deps.logger.warning(
                        "Encode job heartbeat for %s ended: owned by %s, not %s.",
                        job_id, job.get("worker_id"), worker_id,
                    )
                    return
                job.update(
                    {
                        "heartbeat_at": deps.now_iso(),
                        "lease_expires_at": _encode_job_lease_expires_at(deps),
                        "process_pid": process_controller.pid,
                        "updated_at": deps.now_iso(),
                    }
                )
                save_encode_job(connection, job)
        except Exception:
            # A heartbeat that dies leaves a live encoder to be reclaimed as dead, so no error may end this loop.
            deps.logger.exception("Encode job heartbeat update failed for %s; retrying", job_id)


def encode_job_schedule_deadline_loop(
        *,
        schedule_close_deadline_at: str,
        stop_event: threading.Event,
        process_controller: ManagedProcessController,
) -> None:
    deadline = parse_schedule_close_deadline(schedule_close_deadline_at)
    if deadline is None:
        return
    while True:
        remaining_seconds = (deadline - datetime.now(tz=UTC)).total_seconds()
        if remaining_seconds <= 0:
            break
        if stop_event.wait(min(remaining_seconds, 1.0)):
            return
    if not stop_event.is_set():
        process_controller.cancel(ScheduleWindowClosedError(SCHEDULE_CLOSE_ERROR_MESSAGE))


def encode_queue_worker_loop(
        *,
        config_path: Path,
        deps: EncodeQueueRuntimeDeps,
        stop_event: threading.Event,
) -> None:
    run_supervised_worker_loop(
        process_once_fn=lambda: process_encode_queue_once(config_path=config_path, deps=deps),
        poll_seconds=deps.encode_queue_poll_seconds,
        stop_event=stop_event,
        logger=deps.logger,
        failure_message="Encode queue worker pass failed",
    )


def process_encode_queue_once(
        *, config_path: Path, deps: EncodeQueueRuntimeDeps,
) -> None:
    with deps.scratch_admission_lock:
        previous_pass_started = deps.scratch_admission_pass_started
        deps.scratch_admission_pass_started = time.monotonic()
    config = deps.load_config(config_path)
    claimed_jobs: list[dict[str, Any]] = []
    capacity_cache: CapacityCache = {}
    staged_hosts_to_prepare: dict[str, dict[str, Any]] = {}
    with open_db(config.paths.db_path) as connection:
        ensure_queue_state(connection, updated_at=deps.now_iso())
        connection.commit()
        reconcile_encode_jobs(connection, config, deps)
        state = load_queue_state(connection)
        if state.get("stop_requested"):
            for controller in deps.active_encode_process_controllers():
                controller.cancel()
            if running_encode_job_count(connection) > 0:
                return
            state.update({"stop_requested": False, "active_job_id": None, "updated_at": deps.now_iso()})
            save_queue_state(connection, state)
        if state.get("is_paused"):
            _stop_unused_scratch_preparations(config, deps)
            return
        has_queued_work = connection.execute(select(encode_jobs.c.job_id)
                                            .where(encode_jobs.c.status == "queued")
                                            .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
                                            .limit(1)).first() is not None
        has_bypass_work = connection.execute(select(encode_jobs.c.job_id)
                                             .where(encode_jobs.c.status == "queued")
                                             .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
                                             .where(encode_jobs.c.bypass_schedule == 1)
                                             .limit(1)).first() is not None
        with deps.scratch_admission_lock:
            prepared_staged_hosts = dict(deps.scratch_ready_hosts)
        host_rows = _prepared_encode_host_rows(deps.host_runtime_rows(connection, config) if has_queued_work else [],
                                               prepared_staged_hosts)
        blocked_scratch_tokens = {
            token for blocked in _globally_backed_off_encode_hosts(connection, deps, now=datetime.now(tz=UTC)).values()
            for token in _host_identity_tokens(blocked)
        } if has_queued_work else set()

    scratch_capacity_cache: dict[str, int | None] = {}
    now = datetime.now(tz=UTC)
    for host in host_rows:
        if "encode_queue" not in {str(capability).lower() for capability in host.get("capabilities") or []}:
            continue
        if _host_identity_tokens(host) & blocked_scratch_tokens:
            continue
        if not _uses_staged_scratch(host) or not bool(host.get("available")) or not bool(host.get("probe_available", True)):
            continue
        if int(host.get("active_encode_count") or 0) >= int(host.get("max_parallel_encodes") or 1):
            continue
        if not deps.scheduler_allows_encode_run(deps.schedule_profile_policy_for_host(config, host), now=now,
                                               host_payload=host, bypass_schedule=has_bypass_work):
            continue
        key = _scratch_capacity_key(host)
        with deps.scratch_admission_lock:
            sample = deps.scratch_capacity_samples.get(key)
        if sample is not None and (
            (0 < previous_pass_started <= sample.measured_at_monotonic)
            or time.monotonic() - sample.measured_at_monotonic <= 3 * deps.encode_queue_poll_seconds
        ):
            scratch_capacity_cache[key] = sample.free_bytes
        else:
            _launch_scratch_admission_task(config, deps, host)

    with open_db(config.paths.db_path) as connection:
        state = load_queue_state(connection)
        if state.get("is_paused") or state.get("stop_requested"):
            return
        while True:
            next_job = claim_next_runnable_encode_job(
                connection,
                config,
                deps,
                capacity_cache=capacity_cache,
                staged_hosts_to_prepare=staged_hosts_to_prepare,
                prepared_staged_hosts=prepared_staged_hosts,
                scratch_capacity_cache=scratch_capacity_cache,
            )
            if next_job is None:
                break
            claimed_jobs.append(next_job)
        if state.get("active_job_id"):
            state.update({"active_job_id": None, "updated_at": deps.now_iso()})
            save_queue_state(connection, state)

    for job in claimed_jobs:
        try:
            deps.dispatch_encode_job(config_path=config_path, job_id=str(job["job_id"]))
            with deps.scratch_admission_lock:
                for key, prepared_host in list(deps.scratch_ready_hosts.items()):
                    if _host_identity_matches(prepared_host, object_dict(job.get("host"))):
                        deps.scratch_ready_hosts.pop(key, None)
        except Exception as exc:
            deps.logger.exception("Encode job dispatch failed for %s", job["job_id"])
            try:
                with open_db(config.paths.db_path) as connection:
                    failed_job = load_encode_job(connection, str(job["job_id"]))
                    if failed_job is None:
                        continue
                    error_message = f"Encode dispatch failed: {exc}"
                    failure_kind = (
                        "ssh_transport"
                        if _encode_failure_is_ssh_transport(error_message, object_dict(failed_job.get("host")))
                        else "host_unavailable"
                    )
                    transition_encode_job_failure(
                        connection,
                        config,
                        failed_job,
                        deps,
                        failure_kind=failure_kind,
                        error_message=error_message,
                    )
            except Exception:
                deps.logger.exception("Encode dispatch failure recovery failed for %s", job["job_id"])

    for host in staged_hosts_to_prepare.values():
        _launch_scratch_admission_task(config, deps, host, prepare=True)
    _stop_unused_scratch_preparations(config, deps, prepared_staged_hosts)


def claim_next_runnable_encode_job(
        connection: DBClient,
        config: MediaforceConfig,
        deps: EncodeQueueRuntimeDeps,
        *,
        capacity_cache: CapacityCache | None = None,
        staged_hosts_to_prepare: dict[str, dict[str, Any]] | None = None,
        prepared_staged_hosts: dict[str, dict[str, Any]] | None = None,
        scratch_capacity_cache: dict[str, int | None] | None = None,
) -> dict[str, Any] | None:
    intent = read_update_intent(config.paths.db_path.parent)
    if intent is not None and intent.get("phase") != "draining":
        return None
    known_calibrations = connection.execute(
        select(calibration_jobs.c.job_id, calibration_jobs.c.host_json, calibration_jobs.c.sample_item_json)
        .where(calibration_jobs.c.status.in_(("starting", "running")))
    ).mappings().fetchall()
    next_job = load_next_runnable_encode_job(
        connection,
        config,
        deps,
        update_intent=intent,
        capacity_cache=capacity_cache,
        staged_hosts_to_prepare=staged_hosts_to_prepare,
        prepared_staged_hosts=prepared_staged_hosts,
        scratch_capacity_cache=scratch_capacity_cache,
    )
    if next_job is None:
        return None
    worker_id = _encode_job_worker_id()
    now_iso = deps.now_iso()
    claim = update(encode_jobs)
    selected_host = object_dict(next_job.get("host"))
    if _uses_staged_scratch(selected_host):
        tokens = _host_identity_tokens(selected_host) | {str(selected_host.get("label") or "").strip()}
        tokens.discard("")
        new_calibrations = select(calibration_jobs.c.job_id).where(
            calibration_jobs.c.status.in_(("starting", "running")),
            or_(func.trim(func.json_extract(calibration_jobs.c.host_json, "$.key")).in_(tokens),
                func.trim(func.json_extract(calibration_jobs.c.host_json, "$.host")).in_(tokens)),
        )
        if known_calibrations:
            new_calibrations = new_calibrations.where(~or_(*(
                and_(calibration_jobs.c.job_id == row["job_id"],
                     calibration_jobs.c.host_json == row["host_json"],
                     calibration_jobs.c.sample_item_json == row["sample_item_json"])
                for row in known_calibrations
            )))
        # Recheck promises atomically with the claim, without locking during probes or selection.
        claim = claim.where(~new_calibrations.exists())
    connection.commit()
    try:
        with _locked_encode_dispatch(connection), _locked_manifest_cleanup(Path(str(next_job["manifest_path"]))):
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            window = next_job.get("update_window")
            if read_update_intent(config.paths.db_path.parent) != intent or (
                intent is not None and (not isinstance(window, _UpdateWindow) or not window.allows_claim(connection, next_job["update_estimate"]))
            ):
                connection.rollback()
                return None
            update_result = connection.execute(
                claim
                .where(encode_jobs.c.job_id == next_job["job_id"])
                .where(encode_jobs.c.status == "queued")
                .values(
                    status="running",
                    started_at=now_iso,
                    finished_at=None,
                    process_pid=None,
                    leased_at=now_iso,
                    heartbeat_at=now_iso,
                    lease_expires_at=_encode_job_lease_expires_at(deps),
                    worker_id=worker_id,
                    schedule_close_deadline_at=(
                        None if bool(next_job.get("bypass_schedule")) else next_job.get("schedule_close_deadline_at")
                    ),
                    attempt_count=int_value(next_job.get("attempt_count")) + 1,
                    retry_not_before=None,
                    waiting_reason=None,
                    terminal_reason=None,
                    last_failure_kind=None,
                    # A job that was stopped or failed earlier is running again; its old message is stale.
                    error=None,
                    progress_json=json.dumps(_initial_encode_job_progress(next_job, deps), sort_keys=True),
                    updated_at=now_iso,
                )
            )
            connection.commit()
    except BlockingIOError:
        return None
    rowcount = update_result.rowcount
    if callable(rowcount):
        claimed_rowcount = rowcount()
    elif isinstance(rowcount, int):
        claimed_rowcount = rowcount
    else:
        claimed_rowcount = 0
    if claimed_rowcount != 1:
        return None
    claimed_job = load_encode_job(connection, str(next_job["job_id"]))
    if claimed_job is None:
        return None
    sync_encode_job_parent(connection, claimed_job, deps)
    return claimed_job


@dataclass(frozen=True)
class _UpdateWindow:
    job_id: str
    finish: datetime
    sample: bool = False

    def allows_claim(self, connection: DBClient, estimate: EncodeDurationEstimate) -> bool:
        if not estimate.fits_before(self.finish, datetime.now(UTC)):
            return False
        jobs = calibration_jobs if self.sample else encode_jobs
        return connection.execute(select(jobs.c.job_id).where(
            jobs.c.job_id == self.job_id, jobs.c.status.in_(("starting", "running")),
        )).first() is not None


def _update_window(intent: dict, hosts: list[dict[str, Any]], now: datetime) -> _UpdateWindow | None:
    windows = [_UpdateWindow(job, datetime.fromisoformat(finish), sample=True)
               for job, finish in intent.get("sample_finishes", {}).items()]
    originals = intent.get("original_encodes", [])
    for host in hosts:
        for job in host.get("running_jobs", []):
            if job["job_id"] in originals:
                finish = running_encode_finish(job["progress"], now) or now + timedelta(seconds=UNKNOWN_FINISH_ALLOWANCE_SECONDS)
                windows.append(_UpdateWindow(job["job_id"], finish))
    return max(windows, key=lambda window: window.finish, default=None)


def load_next_runnable_encode_job(
        connection: DBClient,
        config: MediaforceConfig,
        deps: EncodeQueueRuntimeDeps,
        *,
        update_intent: dict | None = None,
        capacity_cache: CapacityCache | None = None,
        staged_hosts_to_prepare: dict[str, dict[str, Any]] | None = None,
        prepared_staged_hosts: dict[str, dict[str, Any]] | None = None,
        scratch_capacity_cache: dict[str, int | None] | None = None,
) -> dict[str, Any] | None:
    parent_sync_jobs: dict[str, dict[str, Any]] = {}

    def defer_parent_sync(candidate_job: dict[str, Any]) -> None:
        parent_job_id = str(candidate_job.get("parent_job_id") or "").strip()
        if parent_job_id:
            parent_sync_jobs[parent_job_id] = candidate_job

    def sync_deferred_parents() -> None:
        for pending_job in parent_sync_jobs.values():
            sync_encode_job_parent(connection, pending_job, deps)

    rows = connection.execute(
        select(encode_jobs.c.job_id)
        .where(encode_jobs.c.status == "queued")
        .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
        .order_by(encode_jobs.c.created_at, literal_column("rowid"))
    ).mappings().fetchall()
    now = datetime.now(tz=UTC)
    host_rows = deps.host_runtime_rows(connection, config, now=now) if rows else []
    host_rows = _prepared_encode_host_rows(host_rows, prepared_staged_hosts)
    window = _update_window(update_intent, host_rows, now) if update_intent is not None else None
    if update_intent is not None and (window is None or window.finish <= now):
        return None
    duration_estimation_relevant = window is not None or any(
        parse_schedule_close_deadline(host.get("schedule_closes_at")) is not None
        or str(deps.schedule_profile_policy_for_host(config, host).get("mode") or "anytime") != "anytime"
        for host in host_rows
        if "encode_queue" in {str(capability).lower() for capability in host.get("capabilities") or []}
    )
    duration_samples = load_encode_duration_samples(connection) if duration_estimation_relevant else ()
    globally_blocked_hosts = _globally_backed_off_encode_hosts(connection, deps, now=now) if rows else {}
    manifest_items_cache: dict[Path, list[dict[str, Any]] | None] = {}
    # Only read a job's files for the keep-original backstop when some file is kept at all.
    any_kept_original = bool(rows) and any_keep_decision(connection)
    shared_capacity_cache = capacity_cache if capacity_cache is not None else {}
    running_reserve_state = _running_encode_reserve_state(
        connection,
        config,
        manifest_items_cache=manifest_items_cache,
        reserve_preflight=deps.encode_reserve_preflight,
        capacity_cache=shared_capacity_cache,
    )
    host_selection_cache: dict[
        tuple[str, bool, str, str, str, bool, tuple[tuple[str, int, bool], ...] | None, int | None],
        tuple[dict[str, Any] | None, str | None],
    ] = {}
    scratch_relevant = any(_uses_staged_scratch(host) for host in host_rows)
    scratch_probe_allowed = scratch_capacity_cache is None
    if scratch_capacity_cache is None:
        scratch_capacity_cache = {}
    saw_duration_block = False
    best_fit_candidates: list[
        tuple[tuple[int, float, int], dict[str, Any], dict[str, Any], EncodeDurationEstimate | None]
    ] = []

    def prepare_selected_job(
            candidate_job: dict[str, Any],
            candidate_host: dict[str, Any],
            host_estimate: EncodeDurationEstimate | None,
    ) -> dict[str, Any] | None:
        if _uses_staged_scratch(candidate_host) and not bool(candidate_host.get("available")):
            if staged_hosts_to_prepare is not None:
                staged_hosts_to_prepare[_encode_duration_host_cache_key(candidate_host)] = candidate_host
            name = str(candidate_host.get("label") or candidate_host.get("key") or "the encode computer")
            reason = f"Waiting to start {name} before checking scratch space."
            if candidate_job.get("waiting_reason") != reason:
                candidate_job.update(waiting_reason=reason, updated_at=deps.now_iso(), schedule_close_deadline_at=None)
                save_encode_job(connection, candidate_job)
                defer_parent_sync(candidate_job)
            return None
        if host_estimate is not None and not bool(candidate_job.get("bypass_schedule")):
            candidate_job["admission_estimate"] = _encode_duration_estimate_payload(host_estimate)
        schedule_close_deadline_at = _selected_encode_schedule_close_deadline(candidate_job, candidate_host)
        admission_closes_at = (
            None if candidate_job.get("bypass_schedule")
            else parse_schedule_close_deadline(candidate_host.get("schedule_closes_at"))
        )
        if admission_closes_at is not None and admission_closes_at <= now:
            candidate_job.update(
                {
                    "waiting_reason": SCHEDULE_CLOSE_WAITING_REASON,
                    "schedule_close_deadline_at": None,
                    "updated_at": deps.now_iso(),
                }
            )
            save_encode_job(connection, candidate_job)
            defer_parent_sync(candidate_job)
            return None
        persisted_host_payload = persisted_encode_host_payload(candidate_host)
        if (
                candidate_job.get("waiting_reason")
                or candidate_job.get("host") != persisted_host_payload
                or candidate_job.get("schedule_close_deadline_at") != schedule_close_deadline_at
        ):
            candidate_job.update(
                {
                    "waiting_reason": None,
                    "host": persisted_host_payload,
                    "schedule_close_deadline_at": schedule_close_deadline_at,
                    "updated_at": deps.now_iso(),
                }
            )
            save_encode_job(connection, candidate_job)
            defer_parent_sync(candidate_job)
        if window is not None and host_estimate is not None:
            candidate_job.update(update_window=window, update_estimate=host_estimate)
        return candidate_job

    def reserve_waiting_reason(
            candidate_items: list[dict[str, Any]],
            candidate_host: dict[str, Any],
    ) -> str | None:
        if running_reserve_state.waiting_reason:
            return running_reserve_state.waiting_reason
        reserve = deps.encode_reserve_preflight(
            config,
            candidate_items,
            host=candidate_host,
            capacity_cache=shared_capacity_cache,
            reserved_by_volume=running_reserve_state.reserved_by_volume,
        )
        if not reserve.allowed:
            return str(reserve.waiting_reason or "Waiting for a measurable free-space reserve.")
        return None

    stopped_seasons = set(connection.execute(select(season_redos.c.prefix).where(
        season_redos.c.state.in_(("stopped", "running"))
    )).scalars()) if rows else set()
    for queue_position, row in enumerate(rows):
        job = load_encode_job(connection, str(row["job_id"]))
        if job is None or (update_intent and job["job_id"] in update_intent.get("original_encodes", [])):
            continue
        if stopped_seasons:
            items = _encode_job_estimate_items(job, manifest_items_cache=manifest_items_cache)
            if any(any(str(item.get("rel_path", "")).startswith(prefix + "/") and item.get("redo_season") != prefix
                       for prefix in stopped_seasons) for item in items):
                job.update(status="stopped", terminal_reason="season_stopped", finished_at=deps.now_iso(), updated_at=deps.now_iso())
                save_encode_job(connection, job)
                defer_parent_sync(job)
                continue
        library_key = _encode_job_library_key(job)
        if library_key and library_key not in config.source_root_map:
            waiting_reason = LIBRARY_NOT_COMPRESSING_WAITING_REASON
            if str(job.get("waiting_reason") or "") != waiting_reason:
                job.update({"waiting_reason": waiting_reason, "updated_at": deps.now_iso()})
                save_encode_job(connection, job)
                defer_parent_sync(job)
            continue
        if any_kept_original and remove_kept_encode_files(connection, job, deps.now_iso()):
            defer_parent_sync(job)
            continue
        estimate_items = (
            _encode_job_estimate_items(job, manifest_items_cache=manifest_items_cache)
            if duration_estimation_relevant
            else []
        )
        estimates_by_host: dict[str, EncodeDurationEstimate] = {}

        def estimate_for_host(host: dict[str, Any]) -> EncodeDurationEstimate:
            host_key = _encode_duration_host_cache_key(host)
            host_estimate = estimates_by_host.get(host_key)
            if host_estimate is None:
                host_estimate = estimate_encode_job_duration(estimate_items, host, duration_samples)
                estimates_by_host[host_key] = host_estimate
            return host_estimate

        window_rejected_seconds: dict[str, int] | None = None
        host_rank: Callable[[dict[str, Any]], tuple[int, float, int, str]] | None = None
        admission_key: tuple[tuple[str, int, bool], ...] | None = None
        if estimate_items and not bool(job.get("bypass_schedule")):
            admission_entries = [
                (
                    _encode_duration_host_cache_key(host),
                    estimate_for_host(host).total_seconds,
                    estimate_fits_before_schedule_close(
                        estimate_for_host(host),
                        host,
                        now=now,
                    ),
                )
                for host in host_rows
            ]
            window_rejected_seconds = {
                host_key: seconds for host_key, seconds, admitted in admission_entries if not admitted
            }
            admission_key = tuple(sorted(admission_entries))
            if saw_duration_block:
                host_rank = lambda host: _encode_host_best_fit_score(
                    host,
                    estimate_for_host(host),
                    now=now,
                )
        best_fit_host_selection = host_rank is not None
        scratch_source_size = (
            _scratch_source_size(_encode_reserve_items(
                connection, _encode_job_estimate_items(job, manifest_items_cache=manifest_items_cache),
            )) if scratch_relevant else None
        )

        def scratch_admission_issue(host: dict[str, Any]) -> str | None:
            if not _uses_staged_scratch(host):
                return None
            name = str(host.get("label") or host.get("key") or "the encode computer")
            if scratch_source_size is None:
                return f"Waiting for this file's size before checking scratch space on {name}."
            reservations = [
                running_reserve_state.scratch_reserved_by_host.get(token, 0)
                for token in _host_identity_tokens(host)
            ]
            if any(reserved is None for reserved in reservations):
                return f"Waiting for the active work's scratch-space requirement on {name}."
            reserved_bytes = max((reserved for reserved in reservations if reserved is not None), default=0)
            required_bytes = required_scratch_bytes(scratch_source_size) + reserved_bytes
            cache_key = _scratch_capacity_key(host)
            with deps.scratch_admission_lock:
                checking = cache_key in deps.scratch_admission_tasks or any(
                    _host_identity_matches(host, task_host) for task_host in deps.scratch_admission_task_hosts.values()
                )
                previous_sample = deps.scratch_capacity_samples.get(cache_key)
            awaiting_reading = checking or (
                bool(host.get("available")) and cache_key not in scratch_capacity_cache and not scratch_probe_allowed
            )
            if awaiting_reading:
                # Keep an established waiting reason stable, but never admit using a stale reading.
                if previous_sample is not None:
                    if previous_sample.free_bytes is None:
                        return f"Waiting to measure scratch space on {name}; Mediaforce will check again."
                    if previous_sample.free_bytes < required_bytes:
                        return _scratch_space_wait_reason(name, required_bytes, previous_sample.free_bytes)
                return f"Waiting for the scratch-space check on {name}."
            if not bool(host.get("available")):
                previous = deps.scratch_admission_history.get(cache_key)
                if previous is None or time.monotonic() >= previous.retry_after_monotonic:
                    return None
                if previous.free_bytes is None:
                    return f"Waiting to retry starting {name} after its last unsuccessful check."
                if previous.free_bytes >= required_bytes:
                    return None
                free_bytes = previous.free_bytes
            elif cache_key not in scratch_capacity_cache and scratch_probe_allowed:
                try:
                    scratch_capacity_cache[cache_key] = measure_scratch_free_bytes(host, run_remote_command)
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    scratch_capacity_cache[cache_key] = None
                free_bytes = scratch_capacity_cache[cache_key]
            else:
                free_bytes = scratch_capacity_cache.get(cache_key)
            if free_bytes is None:
                return f"Waiting to measure scratch space on {name}; Mediaforce will check again."
            if free_bytes < required_bytes:
                return _scratch_space_wait_reason(name, required_bytes, free_bytes)
            return None

        def scratch_admission_pending(host: dict[str, Any]) -> bool:
            if not _uses_staged_scratch(host):
                return False
            cooldown = deps.parse_iso(job.get("host_cooldown_until"))
            if cooldown is not None and cooldown > now and (
                _host_identity_tokens(host) & _host_identity_tokens(object_dict(job.get("last_host")))
            ):
                return False
            with deps.scratch_admission_lock:
                checking = any(_host_identity_matches(host, task_host)
                               for task_host in deps.scratch_admission_task_hosts.values())
            return checking or (bool(host.get("available")) and _scratch_capacity_key(host) not in scratch_capacity_cache)

        eligible_hosts = host_rows
        if window is not None:
            if not estimate_items or any(float_value(item.get("duration_seconds")) <= 0 for item in estimate_items):
                continue
            eligible_hosts = [host for host in host_rows if estimate_for_host(host).fits_before(window.finish, now)]
            if not eligible_hosts:
                continue
        tried = object_dict(object_dict(job.get("progress")).get("size_search_computers"))
        if tried and not any(host.get("queue_active") and _host_allows_library(host, library_key)
                             and untried_size_search_computer(host, tried) for host in host_rows):
            progress = dict(object_dict(job["progress"]))
            progress.pop("size_search_computers")
            job.update(status="needs_attention", progress=progress, waiting_reason=None,
                       finished_at=deps.now_iso(), updated_at=deps.now_iso())
            save_encode_job(connection, job)
            defer_parent_sync(job)
            continue
        selection_key = (*_encode_host_selection_key(job), json.dumps(tried, sort_keys=True) if tried else "",
                         best_fit_host_selection, admission_key, scratch_source_size)
        selection = None if window is not None else host_selection_cache.get(selection_key)
        if selection is None:
            selection = select_encode_host(
                connection,
                config,
                job,
                deps,
                host_rows=eligible_hosts,
                now=now,
                window_rejected_seconds=window_rejected_seconds,
                host_rank=host_rank,
                globally_blocked_hosts=globally_blocked_hosts,
                scratch_admission_issue=scratch_admission_issue if scratch_relevant else None,
                scratch_admission_pending=scratch_admission_pending if scratch_relevant and not scratch_probe_allowed else None,
            )
            host_selection_cache[selection_key] = selection
        host_payload, waiting_reason = selection
        if host_payload is None:
            if HOST_WINDOW_TOO_SHORT_REASON in (waiting_reason or ""):
                saw_duration_block = True
            if estimate_items and not bool(job.get("bypass_schedule")):
                impossible_reason = _impossible_encode_window_reason(
                    config,
                    job,
                    estimate_items,
                    host_rows,
                    duration_samples,
                    deps,
                    now=now,
                )
                if impossible_reason is not None:
                    waiting_reason = impossible_reason
            if (
                    str(job.get("waiting_reason") or "") != str(waiting_reason or "")
                    or job.get("schedule_close_deadline_at") is not None
            ):
                job.update(
                    {
                        "waiting_reason": waiting_reason,
                        "schedule_close_deadline_at": None,
                        "updated_at": deps.now_iso(),
                    }
                )
                save_encode_job(connection, job)
                defer_parent_sync(job)
            continue
        reserve_items = _encode_reserve_items(
            connection,
            _encode_job_estimate_items(job, manifest_items_cache=manifest_items_cache),
        )
        host_payload = backup_encode_host(host_payload, reserve_items)
        waiting_reason = reserve_waiting_reason(reserve_items, host_payload)
        if waiting_reason is not None:
            if str(job.get("waiting_reason") or "") != waiting_reason:
                job.update({"waiting_reason": waiting_reason, "updated_at": deps.now_iso()})
                save_encode_job(connection, job)
                defer_parent_sync(job)
            continue
        estimate = (
            estimate_for_host(host_payload)
            if estimate_items and (window is not None or not bool(job.get("bypass_schedule")))
            else None
        )
        if not saw_duration_block or bool(job.get("bypass_schedule")):
            selected_job = prepare_selected_job(job, host_payload, estimate)
            if selected_job is None:
                continue
            sync_deferred_parents()
            return selected_job
        best_fit_candidates.append(
            (
                _encode_best_fit_score(
                    host_payload,
                    estimate,
                    now=now,
                    queue_position=queue_position,
                ),
                job,
                host_payload,
                estimate,
            )
        )
    for _score, job, host_payload, estimate in sorted(best_fit_candidates, key=lambda candidate: candidate[0]):
        reserve_items = _encode_reserve_items(
            connection,
            _encode_job_estimate_items(job, manifest_items_cache=manifest_items_cache),
        )
        waiting_reason = reserve_waiting_reason(reserve_items, host_payload)
        if waiting_reason is not None:
            if str(job.get("waiting_reason") or "") != waiting_reason:
                job.update({"waiting_reason": waiting_reason, "updated_at": deps.now_iso()})
                save_encode_job(connection, job)
                defer_parent_sync(job)
            continue
        selected_job = prepare_selected_job(job, host_payload, estimate)
        if selected_job is not None:
            sync_deferred_parents()
            return selected_job
    sync_deferred_parents()
    return None


def run_encode_job(
        *,
        config_path: Path,
        job_id: str,
        process_controller: ManagedProcessController,
        deps: EncodeQueueRuntimeDeps,
) -> None:
    config = deps.load_config(config_path)
    process_controller.reset()
    with open_db(config.paths.db_path) as connection:
        job = load_encode_job(connection, job_id)
        if job is None:
            return
        library_key = _encode_job_library_key(job)
        if library_key and library_key not in config.source_root_map:
            job.update(
                {
                    "status": "queued",
                    "worker_id": None,
                    "owner_pid": None,
                    "process_pid": None,
                    "schedule_close_deadline_at": None,
                    "waiting_reason": LIBRARY_NOT_COMPRESSING_WAITING_REASON,
                    "updated_at": deps.now_iso(),
                }
            )
            save_encode_job(connection, job)
            sync_encode_job_parent(connection, job, deps)
            return
        manifest_path = Path(job["manifest_path"])
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_items = [object_dict(item) for item in object_list(manifest.get("items"))]
        indexes = _manifest_indexes_for_job(job, manifest_items)
        # Re-read under the lock: a lease renewed while the manifest was read must not be put back.
        connection.commit()
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        job = load_encode_job(connection, job_id)
        if job is None:
            return
        job.update({"process_pid": process_controller.pid, "updated_at": deps.now_iso()})
        save_encode_job(connection, job)

    schedule_close_deadline_at = (
        None
        if bool(job.get("bypass_schedule"))
        else str(job.get("schedule_close_deadline_at") or "").strip() or None
    )
    original_host = object_dict(job.get("host"))
    encode_host = dict(original_host)
    if schedule_close_deadline_at is not None:
        encode_host[SCHEDULE_CLOSE_DEADLINE_KEY] = schedule_close_deadline_at

    progress_write_lock = threading.Lock()
    last_progress_write = 0.0

    def report_progress(progress: dict[str, Any]) -> None:
        nonlocal last_progress_write
        now_monotonic = time.monotonic()
        progress_state = str(progress.get("progress_state") or "")
        if progress_state != "end" and (
                now_monotonic - last_progress_write) < deps.encode_job_progress_write_interval_seconds:
            return
        with progress_write_lock:
            if progress_state != "end" and (
                    now_monotonic - last_progress_write) < deps.encode_job_progress_write_interval_seconds:
                return
            last_progress_write = now_monotonic
        try:
            _persist_encode_job_progress(config_path, job_id, progress, deps)
        except OperationalError as exc:
            if not is_database_busy_failure(str(exc)):
                raise
            # Progress only describes the encode; a write lock held elsewhere must not end or discard it.
            deps.logger.warning("Skipped encode job progress update for %s: %s", job_id, exc.orig)

    heartbeat_stop = threading.Event()
    worker_id = str(job.get("worker_id") or _encode_job_worker_id())
    claimed_attempt = int_value(job.get("attempt_count"))
    claimed_started_at = str(job.get("started_at") or "")
    heartbeat_thread = threading.Thread(
        target=encode_job_heartbeat_loop,
        kwargs={
            "config_path": config_path,
            "job_id": job_id,
            "worker_id": worker_id,
            "stop_event": heartbeat_stop,
            "process_controller": process_controller,
            "deps": deps,
        },
        name=f"encode-heartbeat-{job_id}",
    )
    heartbeat_thread.start()
    schedule_deadline_stop = threading.Event()
    schedule_deadline_thread: threading.Thread | None = None
    if schedule_close_deadline_at is not None:
        schedule_deadline_thread = threading.Thread(
            target=encode_job_schedule_deadline_loop,
            kwargs={
                "schedule_close_deadline_at": schedule_close_deadline_at,
                "stop_event": schedule_deadline_stop,
                "process_controller": process_controller,
            },
            name=f"encode-schedule-deadline-{job_id}",
        )
        schedule_deadline_thread.start()
    final_status: str | None = None
    # Set when Mediaforce's own shutdown, not the owner, stopped this encode.
    restart_stop = False
    schedule_interrupted = False
    failure_kind: str | None = None
    error: str | None = None
    failure: Exception | None = None
    # An owner's Stop whose run on the computer was not confirmed ended stays a Stop and holds the file.
    stop_left_unproven_run: Exception | None = None
    starts_over = False
    started_host_for_job = bool(object_dict(job.get("host")).get("scratch_admission_started"))
    try:
        process_controller.throw_if_cancelled()
        started_host_for_job = deps.ensure_encode_host_ready(config, job.get("host")) or started_host_for_job
        process_controller.throw_if_cancelled()
        with open_db(config.paths.db_path) as connection:
            deps.encode_manifest_items(
                connection,
                config,
                manifest_path,
                manifest,
                indexes,
                overwrite=False,
                process_controller=process_controller,
                host=encode_host,
                progress_callback=report_progress,
                encode_context={
                    "origin": "queue",
                    "encode_job_id": job_id,
                    "encode_worker_id": worker_id,
                },
            )
        schedule_deadline_stop.set()
        if schedule_deadline_thread is not None:
            schedule_deadline_thread.join()
        process_controller.throw_if_cancelled()
        final_status = "completed"
    except ScheduleWindowClosedError as closed:
        if (held := _held_for_unproven_run(closed, job)) is not None:
            failure, failure_kind, error = held
        else:
            schedule_interrupted = True
            error = SCHEDULE_CLOSE_ERROR_MESSAGE
    except ReclaimCancelledError as reclaimed:
        if _encode_job_outputs_completed_by_id(config, job_id):
            final_status = "completed"
            error = None
        elif (held := _held_for_unproven_run(reclaimed, job)) is not None:
            failure, failure_kind, error = held
        else:
            failure_kind = "stale_lease"
            error = STALE_LEASE_RECLAIM_MESSAGE
    except ProcessCancelledError as cancel_error:
        if _encode_job_outputs_completed_by_id(config, job_id):
            final_status = "completed"
            error = None
        elif (isinstance(cancel_error, ControllerShutdownCancelledError)
              and (held := _held_for_unproven_run(cancel_error, job)) is not None):
            failure, failure_kind, error = held
        else:
            stop_left_unproven_run = cancel_error.unproven_remote_run
            final_status = "stopped"
            restart_stop = isinstance(cancel_error, ControllerShutdownCancelledError)
            starts_over = isinstance(cancel_error, StartOverCancelledError)
            with open_db(config.paths.db_path) as connection:
                cleanup = _cleanup_encode_retry_artifacts(
                    connection, manifest_path=manifest_path, indexes=indexes,
                    host=object_dict(job.get("host")), expected_job=load_encode_job(connection, job_id) or job, deps=deps, config=config,
                )
            error = (
                "Encode queue job was stopped and cleaned up."
                if cleanup.outcome is _EncodeRetryArtifactCleanupOutcome.CLEANED
                else STOPPED_CLEANUP_PENDING_MESSAGE
            )
    except Exception as exc:
        deps.logger.exception("Encode job %s failed before terminal transition.", job_id)
        failure = exc
        failure_kind = _classify_encode_failure(exc, job)
        error = quality_error_message(exc)
    finally:
        schedule_deadline_stop.set()
        if schedule_deadline_thread is not None:
            schedule_deadline_thread.join()
        heartbeat_stop.set()
        heartbeat_thread.join()
        with open_db(config.paths.db_path) as connection:
            # Hold the write lock from the ownership check to the write, so a retry claimed in between
            # cannot be overwritten.
            connection.commit()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            job = load_encode_job(connection, job_id)
            if job is not None and not _worker_may_write_terminal_state(
                    job,
                    worker_id,
                    claimed_attempt=claimed_attempt,
                    claimed_started_at=claimed_started_at,
                    failure_kind=failure_kind,
            ):
                deps.logger.warning(
                    "Encode job %s is %s under %s; worker %s leaves its state as it is.",
                    job_id, job.get("status"), job.get("worker_id"), worker_id,
                )
            elif job is not None:
                if schedule_interrupted:
                    transition_encode_job_schedule_close(
                        connection,
                        config,
                        job,
                        deps,
                        expected_worker_id=worker_id,
                        expected_started_at=claimed_started_at,
                    )
                elif final_status is not None:
                    last_host = object_dict(job.get("last_host"))
                    if final_status == "completed":
                        last_host = _reset_host_failure_streak(job)
                    job.update(
                        {
                            "status": final_status,
                            "finished_at": deps.now_iso(),
                            "error": error,
                            "process_pid": None,
                            "leased_at": None,
                            "lease_expires_at": None,
                            "heartbeat_at": None,
                            "worker_id": None,
                            "schedule_close_deadline_at": None,
                            "retry_not_before": None,
                            "waiting_reason": None,
                            "terminal_reason": None,
                            "last_failure_kind": None,
                            "last_host": last_host,
                            "host_cooldown_until": None,
                            "progress": _finalize_encode_job_progress(job, deps=deps, terminal_state=final_status),
                            "updated_at": deps.now_iso(),
                        }
                    )
                    if (final_status == "stopped" and restart_stop
                            and not load_queue_state(connection).get("stop_requested")):
                        # An owner's Stop that raced the shutdown stays an owner's Stop.
                        episode, host_label = _restart_stop_names(job)
                        job.update({
                            "terminal_reason": CONTROLLER_RESTART_STOP_REASON,
                            "error": (
                                f"Stopped when Mediaforce restarted; {episode} will be queued again once "
                                f"its earlier encode on {host_label} is confirmed to have ended."
                            ),
                        })
                    if stop_left_unproven_run is not None:
                        _hold_stopped_file_for_unproven_run(config, job, stop_left_unproven_run)
                        if starts_over:
                            job["terminal_reason"] = STARTS_OVER_TERMINAL_REASON
                    elif starts_over:
                        _start_over(job, deps)
                    save_encode_job(connection, job)
                    sync_encode_job_parent(connection, job, deps)
                elif error is not None:
                    if failure_kind is None:
                        effective_failure_kind = "deterministic"
                    else:
                        effective_failure_kind = failure_kind
                    transition_encode_job_failure(
                        connection,
                        config,
                        job,
                        deps,
                        failure_kind=effective_failure_kind,
                        error_message=error,
                        failure=failure,
                    )
            state = load_queue_state(connection)
            if running_encode_job_count(connection) == 0:
                state.update({"active_job_id": None, "stop_requested": False, "updated_at": deps.now_iso()})
                save_queue_state(connection, state)
        if not process_controller.cleanup_unproven:
            process_controller.reset()

        if started_host_for_job and not _host_has_other_running_jobs(config, job_id, original_host):
            try:
                deps.stop_encode_host_if_configured(config, original_host)
            except Exception as exc:
                deps.logger.warning("Encode host stop command failed for %s: %s", job_id, exc)


def _encode_job_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{threading.current_thread().name}"


def _encode_job_lease_expires_at(deps: EncodeQueueRuntimeDeps) -> str:
    return (datetime.now(tz=UTC) + timedelta(seconds=deps.encode_job_lease_seconds)).isoformat(timespec="seconds")


def _encode_job_schedule_close_due(
        job: dict[str, Any],
        *,
        now: datetime | None = None,
) -> bool:
    if bool(job.get("bypass_schedule")):
        return False
    deadline = parse_schedule_close_deadline(job.get("schedule_close_deadline_at"))
    if deadline is None:
        return False
    current = now.astimezone(UTC) if now is not None else datetime.now(tz=UTC)
    return current >= deadline


def _encode_job_retry_delay_seconds(attempt_count: int, deps: EncodeQueueRuntimeDeps) -> int:
    exponent = max(attempt_count - 1, 0)
    delay = deps.encode_job_retry_base_delay_seconds * (2 ** exponent)
    return min(delay, deps.encode_job_retry_max_delay_seconds)


def _host_has_other_running_jobs(config: MediaforceConfig, job_id: str, host_payload: dict[str, Any] | None) -> bool:
    target_host = object_dict(host_payload)
    target_key = str(target_host.get("key") or target_host.get("host") or target_host.get("label") or "").strip()
    if not target_key:
        return False
    with open_db(config.paths.db_path) as connection:
        sample_reservations = calibration_scratch_reservations(connection, config)
        if _host_identity_tokens(target_host) & sample_reservations.keys():
            return True
        rows = connection.execute(
            select(encode_jobs.c.job_id, encode_jobs.c.host_json)
            .where(encode_jobs.c.status == "running")
            .where(encode_jobs.c.job_id != job_id)
            .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
        ).mappings().fetchall()
    for row in rows:
        host = object_dict(json.loads(str(row["host_json"] or "{}")))
        host_key = str(host.get("key") or host.get("host") or host.get("label") or "").strip()
        if host_key == target_key:
            return True
    return False


def _initial_encode_job_progress(job: dict[str, Any], deps: EncodeQueueRuntimeDeps) -> dict[str, Any]:
    manifest_totals = encode_job_manifest_totals(job)
    progress = {
        **manifest_totals,
        "completed_item_count": 0,
        "completed_duration_seconds": 0.0,
        "overall_completed_duration_seconds": 0.0,
        "remaining_duration_seconds": float_value(manifest_totals.get("total_duration_seconds")),
        "percent_complete": 0.0,
        "progress_state": "starting",
        "fps": None,
        "speed": None,
        "eta_seconds": None,
        "elapsed_seconds": 0.0,
        "out_time_seconds": 0.0,
        "updated_at": deps.now_iso(),
    }
    admission_estimate = object_dict(job.get("admission_estimate"))
    if admission_estimate:
        progress["admission_estimate"] = admission_estimate
    return progress


def _persist_encode_job_progress(
        config_path: Path,
        job_id: str,
        progress: dict[str, Any],
        deps: EncodeQueueRuntimeDeps,
) -> None:
    with open_db(deps.load_config(config_path).paths.db_path) as connection:
        # Locked like the heartbeat, so neither write puts back what the other just wrote.
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        job = load_encode_job(connection, job_id)
        if job is None or str(job.get("status") or "") != "running":
            return
        existing_progress = object_dict(job.get("progress"))
        admission_estimate = object_dict(existing_progress.get("admission_estimate"))
        next_progress = {**progress, "updated_at": deps.now_iso()}
        if admission_estimate:
            next_progress["admission_estimate"] = admission_estimate
        job.update({"progress": next_progress, "updated_at": deps.now_iso()})
        save_encode_job(connection, job)
        sync_encode_job_parent(connection, job, deps)


def _finalize_encode_job_progress(
        job: dict[str, Any],
        *,
        deps: EncodeQueueRuntimeDeps,
        terminal_state: str,
) -> dict[str, Any] | None:
    progress = object_dict(job.get("progress"))
    if not progress:
        return None
    total_duration_seconds = float_value(progress.get("total_duration_seconds"))
    total_item_count = int_value(progress.get("total_item_count") or job.get("item_count"))
    if terminal_state == "completed":
        progress.update(
            {
                "completed_item_count": total_item_count,
                "completed_duration_seconds": total_duration_seconds,
                "overall_completed_duration_seconds": total_duration_seconds,
                "remaining_duration_seconds": 0.0,
                "percent_complete": 100.0,
                "eta_seconds": 0.0,
                "progress_state": "completed",
                "updated_at": deps.now_iso(),
            }
        )
        return progress
    progress.update({"progress_state": terminal_state, "updated_at": deps.now_iso()})
    return progress


def _slept_from_dark_wake(failure: Exception | None) -> bool:
    return isinstance(failure, EncodeConnectionLostError) and failure.dark_wake_sleep


def _encode_failure_is_host_related(failure_kind: str, error_message: str, host_payload: dict[str, Any]) -> bool:
    if failure_kind == "containment_unproven":
        return False
    # A computer that cannot set itself up (its media share would not reconnect, or its tools would not
    # load) judged nothing about the episode: the computer cools down and the episode goes elsewhere.
    if failure_kind in {"controller_storage_unavailable", "host_unavailable", "ssh_transport", "host_configuration"}:
        return True
    return _encode_failure_is_ssh_transport(error_message, host_payload)


def _encode_failure_is_ssh_transport(error_message: str, host_payload: dict[str, Any]) -> bool:
    if str(host_payload.get("mode") or "") != "ssh":
        return False
    lowered = error_message.lower()
    direct_markers = (
        "host key verification failed",
        "could not resolve hostname",
        "temporary failure in name resolution",
        "name or service not known",
        "nodename nor servname provided",
        "no route to host",
        "kex_exchange_identification",
        "ssh_exchange_identification",
        "permission denied (publickey",
        "ssh remote command exited with status 255",
        "ssh:",
    )
    if any(marker in lowered for marker in direct_markers):
        return True
    transport_markers = (
        "connection refused",
        "connection reset",
        "connection timed out",
        "operation timed out",
        "broken pipe",
        "connection closed by",
        "closed by remote host",
    )
    ssh_context_markers = ("remote host", "port 22", "ssh connection")
    return any(marker in lowered for marker in transport_markers) and any(
        marker in lowered for marker in ssh_context_markers
    )


def _quality_temp_setup_is_host_related(message: str) -> bool:
    lowered = message.lower()
    mount_markers = (
        "/volumes/",
        "mount",
        "staging",
        "transcode",
    )
    transport_markers = (
        "operation timed out",
        "connection timed out",
        "broken pipe",
        "connection reset",
        "ssh:",
    )
    return any(marker in lowered for marker in mount_markers) and any(
        marker in lowered for marker in transport_markers
    )


def _encode_failure_is_retryable(failure_kind: str, error_message: str, host_payload: dict[str, Any]) -> bool:
    if failure_kind in {
        "controller_storage_unavailable",
        "worker_restart",
        "stale_lease",
        "host_unavailable",
        "ssh_transport",
        "unreadable_output",
        "host_scratch",
        REMOTE_QUALITY_TIMEOUT_FAILURE_KIND,
        "storage_io",
        "controller_database_busy",
        OUTPUT_NOT_VISIBLE_FAILURE_KIND,
        "unknown",
    }:
        return True
    if failure_kind in {"stopped", "deterministic"}:
        return False
    return _encode_failure_is_host_related(failure_kind, error_message, host_payload)


def _encode_failure_retries_after_attempt_cap(
        failure_kind: str,
        error_message: str,
        host_payload: dict[str, Any],
) -> bool:
    if not _encode_failure_is_host_related(failure_kind, error_message, host_payload):
        return False
    lowered = error_message.lower()
    return not any(marker in lowered for marker in SSH_ACCESS_REFUSED_MARKERS)


def _encode_retry_waiting_reason(*, failure_kind: str, retry_not_before: str) -> str:
    reason = {
        CONTAINMENT_UNPROVEN_FAILURE_KIND: "a quality check that was not confirmed stopped on a computer",
        "worker_restart": "Mediaforce restarted",
        "stale_lease": "a computer stopped reporting in",
        "host_unavailable": "a computer was unavailable",
        "controller_storage_unavailable": "a storage problem on this Mac",
        "ssh_transport": "a lost connection to a computer",
        "host_configuration": "a setup problem on that computer",
        "unreadable_output": "a compressed file that could not be read",
        "host_scratch": "a work folder problem on the computer",
        REMOTE_QUALITY_TIMEOUT_FAILURE_KIND: "a quality check that ran too long on a computer",
        "storage_io": "a problem reading or writing media",
        "controller_media_access": "storage on this Mac being unavailable",
        "controller_database_busy": "a busy moment in Mediaforce",
        OUTPUT_NOT_VISIBLE_FAILURE_KIND: "a finished file this machine could not see",
        "unknown": "an error Mediaforce does not recognise",
    }.get(failure_kind, "a temporary problem")
    return f"retrying after {reason} at {retry_not_before}"


def prepare_terminal_encode_job_for_requeue(
        connection: DBClient,
        job: dict[str, Any],
        *,
        deps: EncodeQueueRuntimeDeps,
        config: MediaforceConfig | None = None,
) -> None:
    if str(job.get("status") or "") not in {"needs_attention", "failed", "stopped"}:
        return
    manifest_path = Path(str(job.get("manifest_path") or "").strip())
    if not str(manifest_path):
        return
    selected_indexes = job.get("manifest_indexes")
    if str(job.get("job_kind") or "") == "folder":
        children = list_child_encode_jobs(connection, str(job.get("job_id") or ""))
        if children:
            for child in children:
                prepare_terminal_encode_job_for_requeue(connection, child, deps=deps, config=config)
            return

    # Legacy and malformed folder jobs may have no child rows or no non-completed child
    # manifest indexes; in those cases, fallback to the job-level indexes to avoid
    # skipping retry cleanup and item resets.
    cleanup = _cleanup_encode_retry_artifacts(
        connection,
        manifest_path=manifest_path,
        indexes=selected_indexes,
        host=object_dict(job.get("host")),
        expected_job=job,
        deps=deps,
        config=config,
    )
    if cleanup.waiting_for_computer:
        raise EncodeRetryWaitsForComputerError(object_dict(job.get("host")))
    if cleanup.outcome is not _EncodeRetryArtifactCleanupOutcome.CLEANED:
        raise HTTPException(
            status_code=409,
            detail="Waiting to stop the earlier attempt and remove its unfinished file before making it again."
            + (f" {cleanup.detail}" if cleanup.detail else ""),
        )


def _cleanup_encode_retry_artifacts(
        connection: DBClient, *, manifest_path: Path, indexes: list[int] | None = None,
        host: dict[str, Any] | None = None, commit_between_items: bool = True,
        cleanup_lock_held: bool = False, expected_job: dict[str, Any] | None = None, deps: EncodeQueueRuntimeDeps,
        config: MediaforceConfig | None = None,
) -> _EncodeRetryArtifactCleanupResult:
    connection.commit()
    try:
        if cleanup_lock_held:
            return _cleanup_encode_retry_artifacts_locked(
                connection, manifest_path=manifest_path, indexes=indexes, host=host,
                commit_between_items=commit_between_items, expected_job=expected_job, deps=deps, config=config,
            )
        with _locked_encode_dispatch(connection), _locked_manifest_cleanup(manifest_path):
            return _cleanup_encode_retry_artifacts_locked(
                connection, manifest_path=manifest_path, indexes=indexes, host=host,
                commit_between_items=commit_between_items, expected_job=expected_job, deps=deps, config=config,
            )
    except BlockingIOError:
        return _EncodeRetryArtifactCleanupResult(
            _EncodeRetryArtifactCleanupOutcome.CLEANUP_DEFERRED,
            detail="The earlier encode cleanup is still finishing; retry when it ends.",
        )


def _cleanup_encode_retry_artifacts_locked(
        connection: DBClient,
        *,
        manifest_path: Path,
        indexes: list[int] | None = None,
        host: dict[str, Any] | None = None,
        commit_between_items: bool = True,
        expected_job: dict[str, Any] | None,
        deps: EncodeQueueRuntimeDeps,
        config: MediaforceConfig | None,
) -> _EncodeRetryArtifactCleanupResult:
    current = None
    if expected_job is not None:
        current = load_encode_job(connection, str(expected_job.get("job_id") or ""))
        identity_fields = ("job_id", "manifest_path", "status", "started_at", "worker_id", "attempt_count")
        if current is None or any(current.get(key) != expected_job.get(key) for key in identity_fields):
            return _EncodeRetryArtifactCleanupResult(
                _EncodeRetryArtifactCleanupOutcome.CLEANUP_DEFERRED,
                detail="The queue attempt changed; refresh the file before retrying.",
            )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _EncodeRetryArtifactCleanupResult(_EncodeRetryArtifactCleanupOutcome.MANIFEST_UNREADABLE)
    active = _active_encode_outputs(connection, config, exclude_job_id=(
        str(expected_job.get("job_id") or "") if expected_job is not None else None))
    if active is None:
        return _EncodeRetryArtifactCleanupResult(
            _EncodeRetryArtifactCleanupOutcome.CLEANUP_DEFERRED,
            detail="An active encode's output ownership could not be checked; retry when it ends.",
        )
    now_iso = deps.now_iso()
    cleanup_succeeded_for_all = True
    staging_cleanup_deferrals: list[_StagingPathCleanupResult] = []
    manifest_items = [object_dict(item) for item in object_list(manifest.get("items"))]
    selected_indexes = [
        index for index in (indexes if isinstance(indexes, list) else range(len(manifest_items)))
        if isinstance(index, int) and 0 <= index < len(manifest_items)
    ]
    if not selected_indexes:
        return _EncodeRetryArtifactCleanupResult(_EncodeRetryArtifactCleanupOutcome.MANIFEST_UNREADABLE)
    if current is not None and _waits_for_quality_run_stop(current):
        if any(_owned_by_active_encode(connection, item.get("library_item_id"), (_manifest_staging_value(config, item, host),),
                                       active)
               for item in (manifest_items[index] for index in selected_indexes)):
            return _ACTIVE_OWNER_CLEANUP_DEFERRAL
        unconfirmed = _confirm_quality_run_stopped(connection, config, current, manifest_items, deps)
        if unconfirmed is not None:
            return unconfirmed
    for index in selected_indexes:
        item = manifest_items[index]
        library_item_id = item.get("library_item_id")
        stage_row = None
        if library_item_id is not None:
            stage_row = connection.execute(
                select(
                    staged_artifacts,
                    library_items.c.status.label("library_status"),
                )
                .select_from(
                    library_items.outerjoin(
                        staged_artifacts,
                        library_items.c.id == staged_artifacts.c.library_item_id,
                    )
                )
                .where(library_items.c.id == library_item_id)
            ).mappings().fetchone()
        library_status = str(stage_row["library_status"] if stage_row is not None else "").strip()
        artifact_present = stage_row is not None and stage_row["staging_path"] is not None
        promoted = artifact_present and stage_row["promoted_at"] is not None
        manifest_staging_value = _manifest_staging_value(config, item, host)
        staging_value = stage_row["staging_path"] if artifact_present else manifest_staging_value
        staging_path = Path(str(staging_value)) if str(staging_value or "").strip() else None
        if _owned_by_active_encode(connection, library_item_id, (staging_value, manifest_staging_value), active):
            return _ACTIVE_OWNER_CLEANUP_DEFERRAL
        complete = (
            promoted
            or library_status in {"encoded", "validated"}
            or (
                artifact_present
                and _staged_output_is_complete({**dict(stage_row), "status": library_status})
            )
        )
        partial_cleanup_deferrals: list[_StagingPathCleanupResult] = []
        partial_paths = {
            partial_output_path(Path(str(value)))
            for value in (staging_value, manifest_staging_value)
            if str(value or "").strip()
        }
        if not promoted:
            for partial_path in partial_paths:
                partial_cleanup_result = _remove_stale_staging_path(
                    partial_path,
                    host=host,
                    ownership_check=(lambda: _assert_cleanup_ownership(
                        connection, int(library_item_id), protected_path=partial_path,
                    )) if library_item_id is not None else None,
                )
                if partial_cleanup_result.outcome is _StagingPathCleanupOutcome.CLEANUP_FAILED:
                    return _EncodeRetryArtifactCleanupResult(
                        _EncodeRetryArtifactCleanupOutcome.CLEANUP_FAILED,
                        detail=partial_cleanup_result.detail,
                    )
                if partial_cleanup_result.outcome is _StagingPathCleanupOutcome.CLEANUP_DEFERRED:
                    partial_cleanup_deferrals.append(partial_cleanup_result)
            if partial_cleanup_deferrals:
                # Keep what blocked the check: "reachable" is only the most common reason.
                return _deferred_cleanup_result(
                    partial_cleanup_deferrals, object_dict(host), deps,
                    fallback_detail="The earlier output could not be checked; retry when its host is reachable.",
                )
        if library_item_id is None or promoted or complete:
            continue
        cleanup_succeeded = True
        if staging_path is not None:
            cleanup_result = _remove_stale_staging_path(
                staging_path,
                host=host,
                ownership_check=(lambda: _assert_cleanup_ownership(
                    connection, int(library_item_id), protected_path=staging_path,
                )) if library_item_id is not None else None,
            )
            if cleanup_result.outcome is _StagingPathCleanupOutcome.CLEANUP_FAILED:
                return _EncodeRetryArtifactCleanupResult(
                    _EncodeRetryArtifactCleanupOutcome.CLEANUP_FAILED,
                    detail=cleanup_result.detail,
                )
            if cleanup_result.outcome is _StagingPathCleanupOutcome.CLEANUP_DEFERRED:
                cleanup_succeeded = False
                staging_cleanup_deferrals.append(cleanup_result)
        if not cleanup_succeeded:
            cleanup_succeeded_for_all = False
            deps.logger.warning(
                "Preserving staged artifact for item %s because cleanup could not reach the target.",
                library_item_id,
            )
            continue
        if artifact_present:
            connection.execute(delete(staged_artifacts).where(staged_artifacts.c.library_item_id == library_item_id))
        if library_status == "encoding":
            connection.execute(
                update(library_items)
                .where(library_items.c.id == library_item_id)
                .where(library_items.c.status == "encoding")
                .values(status="planned", updated_at=now_iso)
            )
        if commit_between_items:
            connection.commit()
    if cleanup_succeeded_for_all:
        return _EncodeRetryArtifactCleanupResult(_EncodeRetryArtifactCleanupOutcome.CLEANED)
    return _deferred_cleanup_result(staging_cleanup_deferrals, object_dict(host), deps)


_ACTIVE_OWNER_CLEANUP_DEFERRAL = _EncodeRetryArtifactCleanupResult(
    _EncodeRetryArtifactCleanupOutcome.CLEANUP_DEFERRED,
    detail="An active encode owns this file or its output; retry when it ends.",
)


def _manifest_staging_value(config: MediaforceConfig | None, item: dict[str, Any], host: dict[str, Any] | None) -> Any:
    if config is not None and (item.get("rel_path") or item.get("staging_path")):
        return str(resolve_item_staging_path(config, item, host=host, host_media_access_for_host=host_media_access_for_host))
    return item.get("staging_path")


def _owned_by_active_encode(
        connection: DBClient, library_item_id: Any, output_values: tuple[Any, ...], active: tuple[set[int], set[str]],
) -> bool:
    active_items, active_paths = active
    return ((library_item_id is not None and _active_standalone_cli_encode(connection, int(library_item_id)))
            or library_item_id in active_items
            or any(str(value) in active_paths for value in output_values if value))


def _encode_retry_artifact_cleanup_error_message(
        job: dict[str, Any],
        detail: str | None,
) -> str:
    host_mode = str(object_dict(job.get("host")).get("mode") or "").strip()
    if host_mode == "ssh":
        prefix = "Remote cleanup rejected the interrupted encode output removal."
    else:
        prefix = "Local or controller cleanup failed while removing interrupted encode output."
    guidance = " Fix the stale path or filesystem permissions, then retry the job."
    if detail:
        return f"{prefix} Details: {detail}.{guidance}"
    return f"{prefix}{guidance}"


def _classify_encode_failure(exc: Exception, job: dict[str, Any]) -> str:
    message = str(exc).lower()
    host_payload = object_dict(job.get("host"))
    if isinstance(exc, HostReadinessError | RemoteQualityTimeoutError):
        return exc.failure_kind
    if isinstance(exc, ProcessDeadlineEnforcementError):
        return "containment_unproven"
    if isinstance(exc, UnreadableEncodeOutputError):
        return "unreadable_output"
    if isinstance(exc, FinishedOutputNotVisibleError):
        return OUTPUT_NOT_VISIBLE_FAILURE_KIND
    if isinstance(exc, EncodeConnectionLostError):
        return "ssh_transport"
    if isinstance(exc, StagedScratchError):
        return "host_scratch"
    if isinstance(exc, PermissionError):
        return "controller_media_access"
    if isinstance(exc, QualityTempSetupError) and _quality_temp_setup_is_host_related(message):
        return "ssh_transport"
    if is_vmaf_model_load_failure(message):
        return "host_configuration"
    if stalled_media_read(exc) or is_storage_io_failure(message):
        return "storage_io"
    if is_database_busy_failure(message):
        return "controller_database_busy"
    if isinstance(exc, CERTAIN_ENCODE_FAILURES) or _encode_failure_has_measured_evidence(str(exc)):
        return "deterministic"
    if _encode_failure_is_ssh_transport(message, host_payload):
        return "ssh_transport"
    if "staging file already exists" in message:
        return "deterministic"
    # Nothing recognised it, so it has not been shown to be certain: retry before asking the owner.
    return "unknown"


def _encode_failure_has_measured_evidence(error_message: str) -> bool:
    """The failure carries a measured result that the failure analysis can act on."""
    return (
        _encode_failure_is_quality_policy_failure(error_message.lower())
        or FINAL_SIZE_MISS_RE.search(error_message) is not None
        or QUALITY_FLOOR_CONFLICT_RE.search(error_message) is not None
    )


def _encode_failure_is_quality_policy_failure(message: str) -> bool:
    return any(
        marker in message
        for marker in (
            "failed to find a suitable crf",
            "quality search did not run",
        )
    )


def _remove_path(path: Path) -> _StagingPathCleanupResult:
    probe = probe_media_path(path)
    if not probe.exists_or_raise():
        return _StagingPathCleanupResult(_StagingPathCleanupOutcome.CLEANED)
    if probe.is_dir:
        return _StagingPathCleanupResult(
            _StagingPathCleanupOutcome.CLEANUP_FAILED,
            detail=f"expected a file but found a directory: {path}",
        )
    try:
        safe_unlink(path)
    except OSError as exc:
        return _StagingPathCleanupResult(
            _StagingPathCleanupOutcome.CLEANUP_FAILED,
            detail=f"{path}: {exc}",
        )
    return _StagingPathCleanupResult(_StagingPathCleanupOutcome.CLEANED)
