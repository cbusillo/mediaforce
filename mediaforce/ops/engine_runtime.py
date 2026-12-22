import fcntl
import json
import logging
import os
import shutil
import threading
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any

from fastapi import HTTPException
from sqlalchemy import literal_column
from sqlalchemy import select

from mediaforce.advisor import TuningPolicyResponse
from mediaforce.tuning.calibration_jobs import load_job, \
    update_job_telemetry
from mediaforce.core.config import MediaforceConfig, load_config, \
    upsert_runtime_folder_policy_override
from mediaforce.core.db import DBClient, open_db
from mediaforce.core.db_tables import calibration_jobs as calibration_jobs_table
from mediaforce.core.db_tables import library_items
from mediaforce.core.db_tables import staged_artifacts
from mediaforce.encoding.encode_queue import DEFAULT_SCHEDULER_POLICY
from mediaforce.execution import (
    build_svt_params,
    detect_video_crop,
    encode_manifest_items,
    effective_video_preset,
    resolve_stream_budget_ledger,
    search_quality_for_source,
    validate_manifest_items,
)
from mediaforce.library.item_presence import LIBRARY_ITEM_PRESENT
from mediaforce.library.media_scopes import resolve_media_scope, scope_rel_path_filter
from mediaforce.library.movie_workflow import classify_movie_path, movie_item_included
from mediaforce.library.planner import build_manifest_item
from mediaforce.library.representatives import RepresentativeSelection, load_representative_selection
from mediaforce.library.candidate_selection import encode_candidate_decisions
from mediaforce.core.process_control import ManagedProcessController, ProcessCancelledError
from mediaforce.encoding.audio_quality import check_sample_audio
from mediaforce.encoding.free_space import encode_reserve_preflight
from mediaforce.encoding.quality import quality_toolchain_identity, run_sample_encode, select_quality_metric
from mediaforce.remote import (
    HostReadinessError,
    HostStatus,
    remote_mount_recovery_supported,
    run_host_lifecycle_command,
)
from mediaforce.review import (
    default_review_timestamps,
    encode_preview_clips,
    generate_compare_clips,
    generate_compare_clips_from_review_pairs,
    recommend_review_moments,
    recommend_review_timestamps,
    review_moment_payload,
    render_source_review_clips,
)
from mediaforce.state_cleanup import purge_transient_artifacts
from mediaforce.tuning.av1_cold_start import plan_av1_cold_start
from mediaforce.core.type_defs import JSONValue, mapping_dict, object_dict, object_list
from mediaforce.core.media_storage import watch_detail_file
from mediaforce.reviewing.clips import review_file_from_url
from mediaforce.tuning.folder_state import state_slug
from mediaforce.tuning.kind_approvals import KindAwareLoader, SeasonKinds
from mediaforce.advising.folder_tuning_runtime import (
    FolderTuningRuntimeDeps,
    multimodal_review_pack_public_view,
    proposal_context_snapshot,
    review_pack_dir,
    build_multimodal_review_pack,
    build_tuning_runtime_toolbelt,
)
from mediaforce.hosts.host_runtime import (
    default_sample_host_key,
    ensure_encode_host_ready,
    ensure_sample_host_ready,
    host_config_for_key,
    host_lifecycle_start_command,
    host_lifecycle_stop_command,
    host_runtime_rows,
    sample_calibration_host_statuses,
    sample_host_options_from_statuses,
)
from mediaforce.hosts.host_status import cached_host_statuses, refresh_host_status_cache, safe_collect_host_statuses
from mediaforce.ops.job_runtime import (
    load_latest_failed_sample_job_state,
    load_latest_failed_target_size_job_state,
    load_retryable_sample_job_state,
)
from mediaforce.tuning.folder_state import (
    FolderStateDeps,
    clear_pending_proposal,
    load_calibration_state,
    load_pending_proposal,
    pending_proposal_public_view,
    review_media_context,
    save_advice_state,
    save_calibration_state,
    save_pending_proposal,
)
from mediaforce.encoding.folder_actions import ActionPayload, FolderItem
from mediaforce.tuning.calibration_runtime import CalibrationRunDeps, restore_staged_artifact as runtime_restore_staged_artifact, \
    run_calibration_job as runtime_run_calibration_job, \
    run_sampled_calibration as runtime_run_sampled_calibration, \
    remove_path as runtime_remove_path, snapshot_staged_artifact as runtime_snapshot_staged_artifact
from mediaforce.encoding.encode_runtime import ControllerShutdownCancelledError, mark_host_cooldowns, \
    sweep_stopped_remote_encodes
from mediaforce.hosts.host_runtime import lifecycle_command_error_detail as runtime_lifecycle_command_error_detail
from mediaforce.ops.worker_leadership import WorkerLeadershipLease
from mediaforce.ops.worker_supervision import SupervisedWorkerHandle, run_supervised_worker_loop
from mediaforce.hosts.host_recovery import process_host_recovery_once
from mediaforce.hosts.host_status import refresh_current_machine_host_statuses
from mediaforce.hosts.recovery_alerts import record_recovery_alerts
from mediaforce.hosts.controller_storage_recovery import (
    process_controller_storage_recovery_once,
)
from mediaforce.encoding.encode_runtime import EncodeQueueRuntimeDeps, \
    encode_job_manifest_totals as runtime_encode_job_manifest_totals, \
    encode_queue_worker_loop as runtime_encode_queue_worker_loop, \
    load_next_runnable_encode_job as runtime_load_next_runnable_encode_job, \
    process_encode_queue_once as runtime_process_encode_queue_once, \
    reconcile_encode_jobs as runtime_reconcile_encode_jobs, \
    recover_encode_queue as runtime_recover_encode_queue, \
    run_encode_job as runtime_run_encode_job, \
    select_encode_host as runtime_select_encode_host, \
    transition_encode_job_failure as runtime_transition_encode_job_failure
from mediaforce.encoding.encode_scheduler import EncodeScheduleTransition, EncodeSchedulerDeps, \
    decorate_encode_queue_for_scheduler as runtime_decorate_encode_queue_for_scheduler, \
    encode_queue_schedule_profiles as runtime_encode_queue_schedule_profiles, \
    encode_queue_scheduler_policy as runtime_encode_queue_scheduler_policy, \
    evaluate_encode_schedule_transition as runtime_evaluate_encode_schedule_transition, \
    format_eta_seconds as runtime_format_eta_seconds, \
    max_encode_schedule_window_seconds as runtime_max_encode_schedule_window_seconds, \
    schedule_profile_policy_for_host as runtime_schedule_profile_policy_for_host, \
    scheduler_allows_encode_run as runtime_scheduler_allows_encode_run
from mediaforce.tuning.folder_tuning_advice import build_run_verdict_payload as runtime_build_run_verdict_payload, \
    calibration_draft_hash as runtime_calibration_draft_hash, \
    job_seed_metadata as runtime_job_seed_metadata, \
    maybe_seed_baseline_policy as runtime_maybe_seed_baseline_policy, \
    operator_requested_experiment as runtime_operator_requested_experiment, \
    parse_audio_bitrate_kbps as runtime_parse_audio_bitrate_kbps, \
    record_run_verdict as runtime_record_run_verdict, review_gate as runtime_review_gate, \
    seed_advice_payload as runtime_seed_advice_payload, \
    summarize_calibration_result as runtime_summarize_calibration_result, \
    tuning_advice_payload as runtime_tuning_advice_payload, \
    tuning_policy_focus as runtime_tuning_policy_focus, \
    tuning_policy_key_paths as runtime_tuning_policy_key_paths, \
    apply_policy_fragment as runtime_apply_policy_fragment
from mediaforce.core.tool_capabilities import metric_support as runtime_metric_support, \
    refresh_metric_support as runtime_refresh_metric_support
from mediaforce.library.catalog_signature import (
    current_catalog_signature as _current_catalog_signature,
    load_catalog_signature as _load_catalog_signature,
    save_catalog_signature as _save_catalog_signature,
)
from mediaforce.ops.job_runtime import JobRuntimeDeps, CalibrationQueueRuntimeDeps, calibration_queue_worker_loop as runtime_calibration_queue_worker_loop, \
    calibration_job_compatibility_key as runtime_calibration_job_compatibility_key, \
    dispatch_calibration_job as runtime_dispatch_calibration_job, \
    expire_calibration_job as runtime_expire_calibration_job, \
    load_job_state as runtime_load_job_state, \
    load_overlapping_job_state as runtime_load_overlapping_job_state, \
    load_scan_job_state as runtime_load_scan_job_state, \
    load_scan_status as runtime_load_scan_status, \
    maybe_schedule_scan as runtime_maybe_schedule_scan, \
    process_calibration_queue_once as runtime_process_calibration_queue_once, \
    repair_stale_scan_runs as runtime_repair_stale_scan_runs, \
    run_scan_job as runtime_run_scan_job, save_job_state as runtime_save_job_state, \
    save_scan_job_state as runtime_save_scan_job_state, scan_is_stale as runtime_scan_is_stale, \
    scan_process_is_alive as runtime_scan_process_is_alive
from mediaforce.ops.operator_work import BoundedEvidenceRunner, start_ready_evidence_work
from mediaforce.ops.settings_runtime import (
    ALWAYS_SCHEDULE_PROFILE,
    DEFAULT_HOST_SCHEDULE_PROFILE,
    canonical_schedule_profile_key as _canonical_schedule_profile_key,
    host_max_parallel_encodes as _host_max_parallel_encodes,
    host_schedule_profile_key as _host_schedule_profile_key,
    normalize_encode_queue_scheduler as _normalize_encode_queue_scheduler,
)

from functools import lru_cache
from mediaforce.core.db_tables import encode_jobs
from mediaforce.encoding.encode_queue import DISPLAY_ENCODE_JOB_KINDS
from mediaforce.encoding.encode_queue import ensure_queue_state
from mediaforce.encoding.encode_queue import repair_persisted_encode_job_hosts
from mediaforce.encoding.encode_queue import unfinished_breakdown_groups
from mediaforce.encoding.encode_queue import unfinished_breakdown_summary
from mediaforce.encoding.encode_queue import unfinished_items_summary
from mediaforce.encoding.plain_failure import plain_failure_summary
from mediaforce.encoding.put_back import reconcile_unfinished_put_backs
from mediaforce.library.background_work import ensure_background_work_state
from mediaforce.library.candidate_selection import CandidateDecision
from mediaforce.library.candidate_selection import candidate_hold_deadline
from mediaforce.library.candidate_selection import project_candidates
from mediaforce.library.evidence_queue import ensure_evidence_queue_state
from mediaforce.library.folder_cards import FolderCard
from mediaforce.library.folder_cards import list_folder_cards
from mediaforce.library.media_scopes import media_group_scope_for_rel_path
from mediaforce.library.media_scopes import resolve_media_scopes
from mediaforce.library.page_state import PageStateSources
from mediaforce.library.page_state import card_page_states
from mediaforce.library.workflow_state import encode_job_attention_counts
from mediaforce.tuning.calibration_runtime import reconcile_pending_review_samples
from mediaforce.tuning.production_approval import approved_output_sizes
from mediaforce.tuning.quality_observations import backfill_quality_search_observations

LOGGER = logging.getLogger("mediaforce.web.app")


MIN_RECOMMENDED_SAVINGS_BYTES = 100 * 1024 * 1024
FULL_SCAN_STALE_AFTER = timedelta(minutes=15)
CATALOG_STALE_AFTER_WITHOUT_AUTOMATIC_REFRESH = timedelta(days=1)
CATALOG_REFRESH_POLL_SECONDS = 60.0
EVIDENCE_AUTOSTART_POLL_SECONDS = 30.0
HELD_FILES_POLL_SECONDS = 60.0
SAMPLE_REMAKE_POLL_SECONDS = 300.0
CATALOG_REFRESH_FAILURE_COOLDOWN = timedelta(minutes=30)
PREFIX_SCAN_STALE_AFTER = timedelta(minutes=15)
SCAN_RETRY_COOLDOWN = timedelta(minutes=5)
SCAN_INTERRUPTED_ERROR = "Background scan was interrupted by a web process restart."
SCAN_SHUTDOWN_GRACE_SECONDS = 10.0
SCAN_FORCED_SHUTDOWN_EXIT_CODE = 70
CALIBRATION_JOB_NOTICE_AFTER = timedelta(hours=1)
SAMPLE_CALIBRATION_CONCURRENCY = 2
FULL_CALIBRATION_CONCURRENCY = 1
CALIBRATION_QUEUE_POLL_SECONDS = 2.0
CALIBRATION_HEARTBEAT_SECONDS = 5.0
ENCODE_QUEUE_POLL_SECONDS = 2.0
ENCODE_JOB_LEASE_SECONDS = 45
ENCODE_JOB_HEARTBEAT_SECONDS = 10.0
ENCODE_JOB_PROGRESS_WRITE_INTERVAL_SECONDS = 1.0
ENCODE_JOB_RETRY_BASE_DELAY_SECONDS = 60
ENCODE_JOB_RETRY_MAX_DELAY_SECONDS = 15 * 60
ENCODE_JOB_MAX_ATTEMPTS = 3
HOST_LIFECYCLE_COMMAND_TIMEOUT_SECONDS = 30
HOST_LIFECYCLE_POLL_SECONDS = 2.0
ENCODE_HOST_COOLDOWN_SECONDS = 10 * 60
CALIBRATION_STAGED_ARTIFACT_COLUMNS = (
    "library_item_id",
    "manifest_run_id",
    "manifest_path",
    "item_index",
    "source_fingerprint",
    "staging_path",
    "staging_size_bytes",
    "staging_mtime_ns",
    "staging_fingerprint",
    "chosen_crf",
    "quality_metric",
    "quality_target",
    "quality_score",
    "encode_command_json",
    "audio_summary_json",
    "subtitle_summary_json",
    "attachment_summary_json",
    "validation_json",
    "staged_at",
    "validated_at",
    "promoted_at",
    "promoted_path",
    "archived_source_path",
    "updated_at",
)
CALIBRATION_EXECUTORS = {
    "sample": ThreadPoolExecutor(max_workers=SAMPLE_CALIBRATION_CONCURRENCY, thread_name_prefix="cal-sample"),
    "full": ThreadPoolExecutor(max_workers=FULL_CALIBRATION_CONCURRENCY, thread_name_prefix="cal-full"),
}
CALIBRATION_SUBMISSIONS: set[str] = set()
CALIBRATION_SUBMISSIONS_LOCK = threading.Lock()
CALIBRATION_SUBMISSIONS_CONDITION = threading.Condition(
    CALIBRATION_SUBMISSIONS_LOCK
)
CALIBRATION_QUEUE_PROCESSES: dict[str, ManagedProcessController] = {}
CALIBRATION_QUEUE_PROCESSES_LOCK = threading.Lock()
ENCODE_QUEUE_PROCESS = ManagedProcessController()
ENCODE_QUEUE_PROCESSES: dict[str, ManagedProcessController] = {}
ENCODE_QUEUE_PROCESSES_LOCK = threading.Lock()
ENCODE_QUEUE_THREADS: dict[str, threading.Thread] = {}
ENCODE_QUEUE_THREADS_CONDITION = threading.Condition()
SCAN_JOB_THREADS: dict[str, threading.Thread] = {}
SCAN_JOB_PROCESS_CONTROLLERS: dict[str, ManagedProcessController] = {}
SCAN_JOB_THREADS_CONDITION = threading.Condition()
PERIODIC_CLEANUP_THREADS: set[threading.Thread] = set()
PERIODIC_CLEANUP_THREADS_CONDITION = threading.Condition()
BACKGROUND_WORKER_LEASES: dict[Path, WorkerLeadershipLease] = {}
BACKGROUND_WORKER_LEASES_LOCK = threading.Lock()


@dataclass(frozen=True, slots=True)
class BackgroundWorkerRuntime:
    lease: WorkerLeadershipLease
    handles: tuple[SupervisedWorkerHandle, ...]

    def stop(self) -> None:
        for handle in self.handles:
            handle.stop()

    def join(self) -> None:
        for handle in self.handles:
            handle.join()

    def release(self) -> None:
        self.lease.release()


_parse_audio_bitrate_kbps = runtime_parse_audio_bitrate_kbps
_operator_requested_experiment = runtime_operator_requested_experiment
_apply_policy_fragment = runtime_apply_policy_fragment


def _read_advice_state(path: Path, *, strict: bool) -> ActionPayload | None:
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        if strict:
            raise
        return None
    if isinstance(payload, dict):
        return payload
    if strict:
        raise ValueError(f"Advice state at {path} must be a JSON object")
    return None


def _load_advice_state(config: MediaforceConfig, prefix: str) -> ActionPayload | None:
    return _read_advice_state(_advice_file(config, prefix), strict=False)


def _load_advice_state_for_queue(config: MediaforceConfig, prefix: str) -> ActionPayload | None:
    try:
        return _read_advice_state(_advice_file(config, prefix), strict=True)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(
            status_code=409,
            detail=(
                "Mediaforce could not read the current review evidence safely. "
                "Repair or rerun the representative test before starting production."
            ),
        ) from exc


@contextmanager
def _locked_advice_state(config: MediaforceConfig, prefix: str) -> Iterator[Path]:
    path = _advice_file(config, prefix)
    lock_path = path.with_name(f".{path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield path
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _merge_quality_risk_records(existing: Any, incoming: Any) -> list[ActionPayload]:
    records = [object_dict(record) for record in object_list(existing)]
    binding_keys = ("kind", "verdict", "sample_job_id", "policy_hash", "source_id", "prefix")
    for raw_record in object_list(incoming):
        record = object_dict(raw_record)
        matching = [
            current
            for current in records
            if all(current.get(key) == record.get(key) for key in binding_keys)
        ]
        records = [
            current
            for current in records
            if not all(current.get(key) == record.get(key) for key in binding_keys)
        ]
        records.append(
            max(
                [*matching, record],
                key=lambda current: _advice_record_timestamp(current.get("created_at")),
            )
        )
    return records[-100:]


def _advice_record_timestamp(value: Any) -> datetime:
    text = str(value or "").strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _merge_advice_state(config: MediaforceConfig, prefix: str, patch: ActionPayload) -> ActionPayload:
    with _locked_advice_state(config, prefix) as path:
        existing = _read_advice_state(path, strict=True) or {}
        merged = {**existing, **patch}
        if "quality_risk_records" in patch:
            merged["quality_risk_records"] = _merge_quality_risk_records(
                existing.get("quality_risk_records"),
                patch.get("quality_risk_records"),
            )
        save_advice_state(path, merged)
    return merged


_build_run_verdict_payload = runtime_build_run_verdict_payload


def _record_run_verdict(config: MediaforceConfig, prefix: str, calibration_payload: dict[str, Any]) -> None:
    runtime_record_run_verdict(
        project_root=config.paths.project_root,
        prefix=prefix,
        calibration_payload=calibration_payload,
        advice_state=_load_advice_state(config, prefix) or {},
        merge_advice_state=lambda proposal_prefix, patch: _merge_advice_state(config, proposal_prefix, patch),
        now_iso=_now_iso,
    )


def _refresh_host_status_cache(config: MediaforceConfig, *, requested: bool = False) -> list[HostStatus]:
    return refresh_host_status_cache(config, requested=requested)


def _safe_collect_host_statuses(config: MediaforceConfig) -> list[HostStatus]:
    return safe_collect_host_statuses(config)


def _cached_host_statuses(config: MediaforceConfig) -> list[HostStatus]:
    return cached_host_statuses(config)


def _host_runtime_rows(
        connection: DBClient,
        config: MediaforceConfig,
        *,
        collect_statuses: Any | None = None,
        now: datetime | None = None,
        include_progress: bool = True,
) -> list[dict[str, Any]]:
    current_time = now or datetime.now(UTC)
    rows = host_runtime_rows(
        connection,
        config,
        safe_collect_statuses=collect_statuses or _safe_collect_host_statuses,
        encode_queue_schedule_profiles=_encode_queue_schedule_profiles,
        host_max_parallel_encodes=_host_max_parallel_encodes,
        host_schedule_profile_key=_host_schedule_profile_key,
        evaluate_encode_schedule_transition=_evaluate_encode_schedule_transition,
        format_eta_seconds=_format_eta_seconds,
        default_host_schedule_profile=DEFAULT_HOST_SCHEDULE_PROFILE,
        now=current_time,
        include_progress=include_progress,
    )
    return mark_host_cooldowns(rows, connection, parse_iso=_parse_iso, now=current_time)


def _cached_computers(connection: DBClient, config: MediaforceConfig) -> list[dict[str, Any]]:
    return _host_runtime_rows(connection, config, collect_statuses=_cached_host_statuses)


def evidence_host_rows(
        config: MediaforceConfig,
        *,
        collect_statuses: Any | None = None,
) -> list[dict[str, Any]]:
    """Encode computers as the encode queue sees them, so measuring follows the same schedules."""
    with open_db(config.paths.db_path) as connection:
        return _host_runtime_rows(connection, config, collect_statuses=collect_statuses)


def _host_config_for_key(config: MediaforceConfig, host_key: str) -> dict[str, Any]:
    return host_config_for_key(config, host_key)


def _host_lifecycle_start_command(host: dict[str, Any] | None) -> str:
    return host_lifecycle_start_command(host)


def _host_lifecycle_stop_command(host: dict[str, Any] | None) -> str:
    return host_lifecycle_stop_command(host)


def _ensure_encode_host_ready(config: MediaforceConfig, host_payload: dict[str, Any] | None) -> bool:
    return ensure_encode_host_ready(
        config,
        host_payload,
        lifecycle_command_timeout_seconds=HOST_LIFECYCLE_COMMAND_TIMEOUT_SECONDS,
        lifecycle_poll_seconds=HOST_LIFECYCLE_POLL_SECONDS,
    )


def _stop_encode_host_if_configured(config: MediaforceConfig, host_payload: dict[str, Any] | None) -> None:
    _ = config
    host = object_dict(host_payload)
    stop_command = _host_lifecycle_stop_command(host)
    if not stop_command:
        return
    result = run_host_lifecycle_command(host, stop_command, timeout=HOST_LIFECYCLE_COMMAND_TIMEOUT_SECONDS)
    if result.returncode != 0:
        raise RuntimeError(runtime_lifecycle_command_error_detail(result, "host stop command failed"))


def _default_sample_host_key(config: MediaforceConfig) -> str:
    return default_sample_host_key(
        config,
        safe_collect_statuses=_safe_collect_host_statuses,
        window_open=lambda status: _sample_host_window_open(config, status),
    )


def _sample_host_window_open(config: MediaforceConfig, status: HostStatus) -> bool:
    return _sample_job_host_window_open(config, asdict(status))


def _sample_job_host_window_open(config: MediaforceConfig, host: dict[str, Any]) -> bool:
    host_key = str(host.get("key") or host.get("host") or host.get("label") or "").strip()
    host_payload = {**_host_config_for_key(config, host_key), **host}
    policy = _schedule_profile_policy_for_host(config, host_payload)
    return _evaluate_encode_schedule_transition(policy, host_payload=host_payload).is_open


def _ensure_sample_host_ready(config: MediaforceConfig, host_payload: dict[str, Any] | None) -> HostStatus:
    status = ensure_sample_host_ready(config, host_payload)
    if not _sample_host_window_open(config, status):
        raise HostReadinessError(
            f"{status.label or status.key} is outside its work window. Make the sample again on a machine inside its window.",
            failure_kind="host_unavailable",
        )
    return status


def _sample_calibration_host_statuses(config: MediaforceConfig) -> list[HostStatus]:
    return sample_calibration_host_statuses(config, safe_collect_statuses=_safe_collect_host_statuses)


def _sample_host_options_from_statuses(
        config: MediaforceConfig,
        statuses: list[HostStatus],
) -> list[dict[str, Any]]:
    return sample_host_options_from_statuses(
        statuses,
        schedule_fields_for_host=lambda status: _sample_host_schedule_fields(config, status),
    )


def _sample_host_schedule_fields(config: MediaforceConfig, status: HostStatus) -> dict[str, Any]:
    host_config = _host_config_for_key(config, status.key)
    host_payload = {**host_config, **asdict(status)}
    policy = _schedule_profile_policy_for_host(config, host_payload)
    schedule_transition = _evaluate_encode_schedule_transition(policy, host_payload=host_payload)
    return {
        **schedule_transition.to_payload(),
        "storage_recovery_available": remote_mount_recovery_supported(config, host_config, status),
    }


def _resolve_sample_host(config: MediaforceConfig, host_key: str) -> HostStatus:
    statuses = {host.key: host for host in _sample_calibration_host_statuses(config)}
    requested_key = host_key.strip()
    if requested_key in {"", "local"}:
        requested_key = _default_sample_host_key(config)
    if not requested_key:
        if statuses:
            raise HTTPException(
                status_code=400,
                detail="No sample machine is inside its work window right now. Try again when one opens.",
            )
        raise HTTPException(
            status_code=400,
            detail="Choose a computer to make samples in Settings.",
        )
    host = statuses.get(requested_key)
    if host is None:
        raise HTTPException(status_code=400, detail="This computer is not available to make samples. Check its settings.")
    if not host.available and not remote_mount_recovery_supported(config, _host_config_for_key(config, host.key), host):
        raise HTTPException(status_code=400, detail=host.message)
    if not _sample_host_window_open(config, host):
        raise HTTPException(
            status_code=400,
            detail=f"{host.label or host.key} is outside its work window. Choose a machine inside its window.",
        )
    return host


def _sample_item(connection: DBClient, config: MediaforceConfig, prefix: str) -> dict[str, Any] | None:
    selection = _representative_selection(connection, config, prefix)
    return selection.primary_item() if selection is not None else None


def _representative_selection(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str,
) -> RepresentativeSelection | None:
    return load_representative_selection(connection, config, prefix)


def _load_folder_staged_items(
        connection: DBClient,
        config: MediaforceConfig,
        normalized_prefix: str,
        *,
        statuses: set[str],
) -> list[FolderItem]:
    normalized_prefix = normalized_prefix.strip().strip("/")
    if not normalized_prefix or not statuses:
        return []
    scope = resolve_media_scope(
        connection,
        normalized_prefix,
        library_types=config.library_type_map,
    )
    rows = connection.execute(
        select(library_items)
        .join(staged_artifacts, staged_artifacts.c.library_item_id == library_items.c.id)
        .where(scope_rel_path_filter(library_items.c.rel_path, scope))
        .where(library_items.c.status.in_(tuple(sorted(statuses))))
        .where(LIBRARY_ITEM_PRESENT)
        .where(staged_artifacts.c.staging_path.is_not(None))
        .where(staged_artifacts.c.promoted_at.is_(None))
        .order_by(library_items.c.rel_path.asc())
    ).mappings().fetchall()
    items: list[FolderItem] = []
    for row in rows:
        if scope.domain == "movie":
            membership = classify_movie_path(str(row["rel_path"]), root=scope.root)
            library = config.library_definition_map.get(scope.root, {})
            policy = object_dict(library.get("policy"))
            if membership is None or not movie_item_included(
                    membership,
                    policy,
                    explicit_exact=scope.match == "exact_item",
            )[0]:
                continue
        item = build_manifest_item(mapping_dict(row), config)
        item["staging_host_label"] = str(row.get("encode_host_label") or "").strip() or None
        item["staging_host_key"] = str(row.get("encode_host_key") or "").strip() or None
        item["staging_media_access"] = str(row.get("encode_media_access") or "").strip() or None
        items.append(item)
    return items


_metric_support = runtime_metric_support
_refresh_metric_support = runtime_refresh_metric_support
_tuning_policy_focus = runtime_tuning_policy_focus
_tuning_policy_key_paths = runtime_tuning_policy_key_paths


def _folder_tuning_runtime_deps() -> FolderTuningRuntimeDeps:
    return FolderTuningRuntimeDeps(
        tuning_policy_focus=_tuning_policy_focus,
        summarize_calibration_result=_summarize_calibration_result,
        tuning_policy_key_paths=_tuning_policy_key_paths,
        review_media_context=_review_media_context,
        review_file_from_url=_review_file_from_url,
        review_url=_review_url,
        slug=state_slug,
    )


def _proposal_context_snapshot(
        *,
        goal: str,
        current_policy: dict[str, Any],
        sample_item: dict[str, Any],
        runtime_toolbelt: dict[str, Any] | None = None,
        learning_context: list[dict[str, Any]] | None = None,
        recent_calibration: dict[str, Any] | None = None,
        summary: dict[str, Any] | None = None,
        metric_support: dict[str, Any] | None = None,
        requested_experiment: dict[str, Any] | None = None,
        multimodal_review_pack: dict[str, Any] | None = None,
        review_artifact_critique: dict[str, Any] | None = None,
        latest_failed_sample_job: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return proposal_context_snapshot(
        _folder_tuning_runtime_deps(),
        goal=goal,
        current_policy=current_policy,
        sample_item=sample_item,
        runtime_toolbelt=runtime_toolbelt,
        learning_context=learning_context,
        recent_calibration=recent_calibration,
        summary=summary,
        metric_support=metric_support,
        requested_experiment=requested_experiment,
        multimodal_review_pack=multimodal_review_pack,
        review_artifact_critique=review_artifact_critique,
        latest_failed_sample_job=latest_failed_sample_job,
    )


def _build_tuning_runtime_toolbelt(
        *,
        sample_item: dict[str, Any],
        current_policy: dict[str, Any],
        calibration: dict[str, Any] | None,
        metric_support: dict[str, bool],
        operator_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return build_tuning_runtime_toolbelt(
        _folder_tuning_runtime_deps(),
        sample_item=sample_item,
        current_policy=current_policy,
        calibration=calibration,
        metric_support=metric_support,
        operator_request=operator_request,
    )


def _build_multimodal_review_pack(
        *,
        config: MediaforceConfig,
        sample_item: dict[str, Any],
        current_policy: dict[str, Any],
        calibration: dict[str, Any] | None,
        output_dir: Path,
) -> dict[str, Any] | None:
    return build_multimodal_review_pack(
        _folder_tuning_runtime_deps(),
        config=config,
        sample_item=sample_item,
        current_policy=current_policy,
        calibration=calibration,
        output_dir=output_dir,
    )


def _review_pack_dir(config: MediaforceConfig, prefix: str, request_id: str | None = None) -> Path:
    return review_pack_dir(_folder_tuning_runtime_deps(), config, prefix, request_id)


def _multimodal_review_pack_public_view(
        config: MediaforceConfig,
        review_pack: dict[str, Any] | None,
) -> dict[str, Any] | None:
    return multimodal_review_pack_public_view(_folder_tuning_runtime_deps(), config, review_pack)


def _encode_scheduler_deps() -> EncodeSchedulerDeps:
    return EncodeSchedulerDeps(
        normalize_encode_queue_scheduler=_normalize_encode_queue_scheduler,
        canonical_schedule_profile_key=_canonical_schedule_profile_key,
        default_host_schedule_profile=DEFAULT_HOST_SCHEDULE_PROFILE,
        always_schedule_profile=ALWAYS_SCHEDULE_PROFILE,
        default_scheduler_policy=DEFAULT_SCHEDULER_POLICY,
        encode_job_manifest_totals=runtime_encode_job_manifest_totals,
    )


def _encode_queue_scheduler_policy(config: MediaforceConfig) -> dict[str, Any]:
    return runtime_encode_queue_scheduler_policy(config, _encode_scheduler_deps())


def _encode_queue_schedule_profiles(config: MediaforceConfig) -> dict[str, dict[str, Any]]:
    return runtime_encode_queue_schedule_profiles(config, _encode_scheduler_deps())


def _schedule_profile_policy_for_host(config: MediaforceConfig, host_payload: dict[str, Any] | None) -> dict[str, Any]:
    return runtime_schedule_profile_policy_for_host(config, host_payload, _encode_scheduler_deps())


def _evaluate_encode_schedule_transition(
        policy: dict[str, Any],
        *,
        bypass_schedule: bool = False,
        now: datetime | None = None,
        host_payload: dict[str, Any] | None = None,
) -> EncodeScheduleTransition:
    return runtime_evaluate_encode_schedule_transition(
        policy,
        _encode_scheduler_deps(),
        bypass_schedule=bypass_schedule,
        now=now,
        host_payload=host_payload,
    )


def _scheduler_allows_encode_run(
        policy: dict[str, Any],
        *,
        bypass_schedule: bool = False,
        now: datetime | None = None,
        host_payload: dict[str, Any] | None = None,
) -> bool:
    return runtime_scheduler_allows_encode_run(
        policy,
        _encode_scheduler_deps(),
        bypass_schedule=bypass_schedule,
        now=now,
        host_payload=host_payload,
    )


def _max_encode_schedule_window_seconds(
        policy: dict[str, Any],
        *,
        now: datetime | None = None,
        host_payload: dict[str, Any] | None = None,
) -> float | None:
    return runtime_max_encode_schedule_window_seconds(
        policy,
        _encode_scheduler_deps(),
        now=now,
        host_payload=host_payload,
    )


def _format_eta_seconds(seconds: float | None) -> str | None:
    return runtime_format_eta_seconds(seconds)


def _decorate_encode_queue_for_scheduler(config: MediaforceConfig, encode_queue: dict[str, Any]) -> dict[str, Any]:
    return runtime_decorate_encode_queue_for_scheduler(config, encode_queue, _encode_scheduler_deps())


def _state_web_dir(config: MediaforceConfig) -> Path:
    state_dir = config.paths.web_state_dir
    state_dir.mkdir(parents=True, exist_ok=True)
    return state_dir


def _calibration_file(config: MediaforceConfig, prefix: str) -> Path:
    return _state_web_dir(config) / f"{state_slug(prefix)}.json"


def _advice_file(config: MediaforceConfig, prefix: str) -> Path:
    return _state_web_dir(config) / f"{state_slug(prefix)}.advice.json"


def _proposal_file(config: MediaforceConfig, prefix: str) -> Path:
    return _state_web_dir(config) / f"{state_slug(prefix)}.proposal.json"


def _job_file(config: MediaforceConfig, prefix: str) -> Path:
    return _state_web_dir(config) / f"{state_slug(prefix)}.job.json"


def _scan_job_file(config: MediaforceConfig, prefix: str | None) -> Path:
    name = "full-catalog" if prefix is None else f"prefix-{prefix}"
    return _state_web_dir(config) / f"scan-{state_slug(name)}.job.json"


def _scan_job_files(config: MediaforceConfig) -> tuple[Path, ...]:
    return tuple(sorted(_state_web_dir(config).glob("scan-*.job.json")))


_calibration_draft_hash = runtime_calibration_draft_hash
_review_gate = runtime_review_gate


def _folder_state_deps() -> FolderStateDeps:
    return FolderStateDeps(
        review_file_from_url=_review_file_from_url,
        load_advice_state=_load_advice_state,
        calibration_draft_hash=_calibration_draft_hash,
        tuning_policy_focus=_tuning_policy_focus,
        pending_proposal_trace_public_view=_pending_proposal_trace_public_view,
    )


def _load_saved_calibration_state(config: MediaforceConfig, prefix: str) -> ActionPayload | None:
    return load_calibration_state(_folder_state_deps(), config, prefix, _calibration_file(config, prefix))


_season_kinds = SeasonKinds()
_load_calibration_state = KindAwareLoader(_load_saved_calibration_state, _season_kinds)


def _load_calibration_state_for_boundary(config: MediaforceConfig, prefix: str) -> ActionPayload | None:
    return load_calibration_state(
        _folder_state_deps(),
        config,
        prefix,
        _calibration_file(config, prefix),
        verify_boundary_artifact=True,
    )


def _save_calibration_state(config: MediaforceConfig, prefix: str, payload: ActionPayload) -> None:
    save_calibration_state(_calibration_file(config, prefix), payload, calibration_draft_hash=_calibration_draft_hash)


def _review_media_context(calibration: dict[str, Any] | None) -> dict[str, Any]:
    return review_media_context(calibration)


def _save_advice_state(config: MediaforceConfig, prefix: str, advice: ActionPayload) -> None:
    with _locked_advice_state(config, prefix) as path:
        try:
            existing = _read_advice_state(path, strict=True) or {}
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            existing = {}
        payload = dict(advice)
        if existing.get("quality_risk_records") or payload.get("quality_risk_records"):
            payload["quality_risk_records"] = _merge_quality_risk_records(
                existing.get("quality_risk_records"),
                payload.get("quality_risk_records"),
            )
        save_advice_state(path, payload)


def _load_pending_proposal(config: MediaforceConfig, prefix: str) -> dict[str, Any] | None:
    return load_pending_proposal(_proposal_file(config, prefix))


def _save_pending_proposal(config: MediaforceConfig, prefix: str, payload: dict[str, Any]) -> None:
    save_pending_proposal(_proposal_file(config, prefix), payload)


def _clear_pending_proposal(config: MediaforceConfig, prefix: str) -> None:
    clear_pending_proposal(_proposal_file(config, prefix))


def _pending_proposal_public_view(
        payload: dict[str, Any] | None,
        *,
        stale_plan: bool = False,
) -> dict[str, Any] | None:
    return pending_proposal_public_view(_folder_state_deps(), payload, stale_plan=stale_plan)


def _pending_proposal_trace_public_view(trace: dict[str, Any]) -> dict[str, Any] | None:
    if not trace:
        return None
    proposed_policy = trace.get("proposed_policy")
    context = object_dict(trace.get("context"))
    current_policy = object_dict(context.get("current_policy"))
    if current_policy:
        context["current_policy"] = _tuning_policy_focus(current_policy)
    proposed_policy_payload = object_dict(proposed_policy)
    return {
        "prompt_version": trace.get("prompt_version"),
        "raw_response": trace.get("raw_response"),
        "proposed_policy": _tuning_policy_focus(proposed_policy_payload) if proposed_policy_payload else {},
        "context": context,
    }


def _job_runtime_deps() -> JobRuntimeDeps:
    return JobRuntimeDeps(
        parse_iso=_parse_iso,
        now_iso=_now_iso,
        run_scan_job=_run_scan_job,
        scan_process_is_alive=_scan_process_is_alive,
        current_catalog_signature=_current_catalog_signature,
        load_catalog_signature=_load_catalog_signature,
        load_scan_job_state=_load_scan_job_state,
        save_scan_job_state=_save_scan_job_state,
        calibration_job_notice_after=CALIBRATION_JOB_NOTICE_AFTER,
        full_scan_stale_after=FULL_SCAN_STALE_AFTER,
        prefix_scan_stale_after=PREFIX_SCAN_STALE_AFTER,
        scan_retry_cooldown=SCAN_RETRY_COOLDOWN,
        scan_interrupted_error=SCAN_INTERRUPTED_ERROR,
        save_catalog_signature=_save_catalog_signature,
        start_scan_job_thread=_start_scan_job_thread,
        list_scan_job_files=_scan_job_files,
    )


def _calibration_queue_runtime_deps() -> CalibrationQueueRuntimeDeps:
    return CalibrationQueueRuntimeDeps(
        now_iso=_now_iso,
        run_calibration_job=_run_calibration_job,
        job_seed_metadata=_job_seed_metadata,
        save_job_state=_save_job_state,
        mark_calibration_submission_complete=_mark_calibration_submission_complete,
        register_calibration_process_controller=_register_calibration_process_controller,
        unregister_calibration_process_controller=_unregister_calibration_process_controller,
        submission_cleanup_callback=_submission_cleanup_callback,
        calibration_submissions=CALIBRATION_SUBMISSIONS,
        calibration_submissions_lock=CALIBRATION_SUBMISSIONS_LOCK,
        calibration_executors=CALIBRATION_EXECUTORS,
        sample_calibration_concurrency=SAMPLE_CALIBRATION_CONCURRENCY,
        full_calibration_concurrency=FULL_CALIBRATION_CONCURRENCY,
        calibration_queue_poll_seconds=CALIBRATION_QUEUE_POLL_SECONDS,
        host_window_open=_sample_job_host_window_open,
    )


def _encode_queue_runtime_deps() -> EncodeQueueRuntimeDeps:
    return EncodeQueueRuntimeDeps(
        load_config=load_config,
        now_iso=_now_iso,
        parse_iso=_parse_iso,
        host_runtime_rows=_host_runtime_rows,
        schedule_profile_policy_for_host=_schedule_profile_policy_for_host,
        scheduler_allows_encode_run=_scheduler_allows_encode_run,
        max_encode_schedule_window_seconds=_max_encode_schedule_window_seconds,
        host_lifecycle_start_command=_host_lifecycle_start_command,
        ensure_encode_host_ready=_ensure_encode_host_ready,
        stop_encode_host_if_configured=_stop_encode_host_if_configured,
        encode_manifest_items=encode_manifest_items,
        dispatch_encode_job=_dispatch_encode_job,
        active_encode_process_controllers=_active_encode_process_controllers,
        encode_reserve_preflight=encode_reserve_preflight,
        logger=LOGGER,
        encode_queue_poll_seconds=ENCODE_QUEUE_POLL_SECONDS,
        encode_job_lease_seconds=ENCODE_JOB_LEASE_SECONDS,
        encode_job_heartbeat_seconds=ENCODE_JOB_HEARTBEAT_SECONDS,
        encode_job_progress_write_interval_seconds=ENCODE_JOB_PROGRESS_WRITE_INTERVAL_SECONDS,
        encode_job_retry_base_delay_seconds=ENCODE_JOB_RETRY_BASE_DELAY_SECONDS,
        encode_job_retry_max_delay_seconds=ENCODE_JOB_RETRY_MAX_DELAY_SECONDS,
        encode_job_max_attempts=ENCODE_JOB_MAX_ATTEMPTS,
        encode_host_cooldown_seconds=ENCODE_HOST_COOLDOWN_SECONDS,
        live_encode_job_controller=_live_encode_job_controller,
    )


def _calibration_run_deps() -> CalibrationRunDeps:
    return CalibrationRunDeps(
        now_iso=_now_iso,
        ensure_sample_host_ready=_ensure_sample_host_ready,
        load_job_state=_load_job_state,
        sample_item=_sample_item,
        save_job_state=_save_job_state,
        update_job_telemetry=update_job_telemetry,
        calibration_job_compatibility_key=runtime_calibration_job_compatibility_key,
        calibration_heartbeat_seconds=CALIBRATION_HEARTBEAT_SECONDS,
        save_calibration_state=_save_calibration_state,
        record_run_verdict=_record_run_verdict,
        summarize_calibration_result=_summarize_calibration_result,
        calibration_mode_for_action=_calibration_mode_for_action,
        effective_video_preset=effective_video_preset,
        search_quality_for_source=search_quality_for_source,
        run_sample_encode=run_sample_encode,
        detect_video_crop=detect_video_crop,
        recommend_review_timestamps=recommend_review_timestamps,
        recommend_review_moments=recommend_review_moments,
        review_moment_payload=review_moment_payload,
        default_review_timestamps=default_review_timestamps,
        encode_preview_clips=encode_preview_clips,
        render_source_review_clips=render_source_review_clips,
        generate_compare_clips_from_review_pairs=generate_compare_clips_from_review_pairs,
        resolve_stream_budget_ledger=resolve_stream_budget_ledger,
        build_svt_params=build_svt_params,
        review_url=_review_url,
        encode_manifest_items=encode_manifest_items,
        validate_manifest_items=validate_manifest_items,
        generate_compare_clips=generate_compare_clips,
        staged_artifact_columns=CALIBRATION_STAGED_ARTIFACT_COLUMNS,
        quality_toolchain_identity=quality_toolchain_identity,
        select_quality_metric=select_quality_metric,
        plan_av1_cold_start=_plan_av1_cold_start_for_calibration,
        check_sample_audio=check_sample_audio,
    )


def _plan_av1_cold_start_for_calibration(
        *,
        config: MediaforceConfig,
        prefix: str,
        sample_item: dict[str, Any],
        compatibility_payload: dict[str, Any],
        configured_min_crf: int,
        configured_max_crf: int,
        as_of: str,
) -> Any:
    with open_db(config.paths.db_path) as connection:
        return plan_av1_cold_start(
            connection,
            sample_item=sample_item,
            prefix=prefix,
            compatibility_payload=compatibility_payload,
            configured_min_crf=configured_min_crf,
            configured_max_crf=configured_max_crf,
            as_of=as_of,
        )


def _load_job_state(connection: DBClient, config: MediaforceConfig, prefix: str) -> dict[str, Any] | None:
    return runtime_load_job_state(connection, config, prefix, _job_runtime_deps())


def _load_overlapping_job_state(connection: DBClient, config: MediaforceConfig, prefix: str) -> dict[str, Any] | None:
    return runtime_load_overlapping_job_state(connection, config, prefix, _job_runtime_deps())


def _load_retryable_sample_job_state(connection: DBClient, config: MediaforceConfig, prefix: str) -> dict[str, Any] | None:
    return load_retryable_sample_job_state(connection, config, prefix, _job_runtime_deps())


def _load_latest_failed_sample_job_state(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str,
) -> dict[str, Any] | None:
    return load_latest_failed_sample_job_state(connection, config, prefix, _job_runtime_deps())


def _load_latest_failed_target_size_job_state(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str,
) -> dict[str, Any] | None:
    return load_latest_failed_target_size_job_state(connection, config, prefix, _job_runtime_deps())


def _save_job_state(
        connection: DBClient, config: MediaforceConfig, prefix: str, payload: dict[str, Any]
) -> None:
    runtime_save_job_state(connection, config, prefix, payload, _job_runtime_deps())


def _expire_calibration_job(
        connection: DBClient, config: MediaforceConfig, prefix: str, job: dict[str, Any]
) -> dict[str, Any]:
    return runtime_expire_calibration_job(connection, config, prefix, job, _job_runtime_deps())


def _load_scan_job_state(config: MediaforceConfig, prefix: str | None) -> dict[str, Any] | None:
    return runtime_load_scan_job_state(config, prefix, _scan_job_file)


def _load_scan_status(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str | None,
) -> dict[str, Any] | None:
    return runtime_load_scan_status(connection, config, prefix, _job_runtime_deps())


def _save_scan_job_state(config: MediaforceConfig, prefix: str | None, payload: dict[str, Any]) -> None:
    runtime_save_scan_job_state(config, prefix, payload, _scan_job_file)


def _maybe_schedule_scan(
        connection: DBClient, config: MediaforceConfig, prefix: str | None, *, force: bool = False
) -> dict[str, Any] | None:
    return runtime_maybe_schedule_scan(connection, config, prefix, _job_runtime_deps(), force=force)


def _scan_is_stale(connection: DBClient, config: MediaforceConfig, prefix: str | None) -> bool:
    return runtime_scan_is_stale(
        connection, config, prefix, _job_runtime_deps(),
        full_stale_after=_catalog_stale_after(config),
    )


def _catalog_stale_after(config: MediaforceConfig) -> timedelta:
    # One missed refresh is not yet stale; with automatic refresh off, a day without one is.
    interval = config.catalog_refresh_interval
    return interval * 2 if interval is not None else CATALOG_STALE_AFTER_WITHOUT_AUTOMATIC_REFRESH


def _scan_process_is_alive(pid: JSONValue) -> bool:
    return runtime_scan_process_is_alive(pid)


def _repair_stale_scan_runs(connection: DBClient, config: MediaforceConfig) -> int:
    return runtime_repair_stale_scan_runs(connection, config, _job_runtime_deps())


def _parse_iso(value: JSONValue) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _calibration_mode_for_action(action: str) -> str:
    return "full" if action == "confirm_full" else "sample"


def _folder_encode_candidate_count(connection: DBClient, config: MediaforceConfig, prefix: str) -> int:
    return sum(
        decision.eligible
        for decision in encode_candidate_decisions(connection, config, prefixes=[prefix])
    )


def _review_url(config: MediaforceConfig, output_path: Path) -> str:
    relative = output_path.relative_to(config.paths.review_dir)
    return f"/review-media/{relative.as_posix()}"


def _review_file_from_url(config: MediaforceConfig, value: str) -> Path | None:
    path = review_file_from_url(config.paths.review_dir, value)
    if path is not None:
        watch_detail_file(path)
    return path


def _remove_path_if_exists(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    except FileNotFoundError:
        return
    except OSError:
        return


def _upsert_override(file_path: Path, prefix: str, policy: ActionPayload) -> None:
    # Bench-saved profiles are local operator state, so persist them beside the
    # runtime settings rather than mutating repo-tracked TOML defaults.
    upsert_runtime_folder_policy_override(file_path, prefix, policy)


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def _recover_calibration_jobs(connection: DBClient, config: MediaforceConfig) -> None:
    running_rows = connection.execute(
        select(calibration_jobs_table.c.job_id)
        .where(
            calibration_jobs_table.c.status == "running",
            (calibration_jobs_table.c.owner_pid.is_(None)) | (calibration_jobs_table.c.owner_pid != os.getpid()),
        )
        .order_by(calibration_jobs_table.c.created_at, literal_column("rowid"))
    ).mappings().fetchall()
    for row in running_rows:
        payload = load_job(connection, str(row["job_id"]))
        if payload is None:
            continue
        _expire_calibration_job(connection, config, str(payload["prefix"]), payload)


def _recover_encode_queue(connection: DBClient, config: MediaforceConfig) -> None:
    runtime_recover_encode_queue(connection, config, _encode_queue_runtime_deps())


def _reconcile_encode_jobs(
        connection: DBClient, config: MediaforceConfig, *, restart_recovery: bool = False
) -> None:
    runtime_reconcile_encode_jobs(connection, config, _encode_queue_runtime_deps(), restart_recovery=restart_recovery)


def _encode_job_manifest_totals(job: dict[str, Any]) -> dict[str, Any]:
    return runtime_encode_job_manifest_totals(job)


def _transition_encode_job_failure(
        connection: DBClient,
        config: MediaforceConfig,
        job: dict[str, Any],
        *,
        failure_kind: str,
        error_message: str,
) -> None:
    runtime_transition_encode_job_failure(
        connection,
        config,
        job,
        _encode_queue_runtime_deps(),
        failure_kind=failure_kind,
        error_message=error_message,
    )


def _select_encode_host(connection: DBClient, config: MediaforceConfig, job: dict[str, Any]) -> tuple[
    dict[str, Any] | None, str | None]:
    return runtime_select_encode_host(connection, config, job, _encode_queue_runtime_deps())


def _dispatch_calibration_job(config: MediaforceConfig, job_payload: dict[str, Any]) -> None:
    runtime_dispatch_calibration_job(config, job_payload, _calibration_queue_runtime_deps())


def _start_calibration_queue_worker(
        config: MediaforceConfig,
) -> SupervisedWorkerHandle:
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_calibration_queue_worker_loop,
        kwargs={
            "config_path": config.paths.config_path,
            "stop_event": stop_event,
        },
        name="calibration-queue-worker",
    )
    thread.start()
    return SupervisedWorkerHandle(thread=thread, stop_event=stop_event)


def _calibration_queue_worker_loop(
        *,
        config_path: Path,
        stop_event: threading.Event,
) -> None:
    runtime_calibration_queue_worker_loop(
        config_path=config_path,
        deps=_calibration_queue_runtime_deps(),
        logger=LOGGER,
        stop_event=stop_event,
    )


def _process_calibration_queue_once(*, config_path: Path) -> None:
    runtime_process_calibration_queue_once(config_path=config_path, deps=_calibration_queue_runtime_deps())


def _mark_calibration_submission_complete(job_id: str) -> None:
    with CALIBRATION_SUBMISSIONS_CONDITION:
        CALIBRATION_SUBMISSIONS.discard(job_id)
        CALIBRATION_SUBMISSIONS_CONDITION.notify_all()


def _wait_for_calibration_submissions() -> None:
    with CALIBRATION_SUBMISSIONS_CONDITION:
        while CALIBRATION_SUBMISSIONS:
            CALIBRATION_SUBMISSIONS_CONDITION.wait()


def _register_calibration_process_controller(job_id: str, controller: ManagedProcessController) -> None:
    with CALIBRATION_QUEUE_PROCESSES_LOCK:
        CALIBRATION_QUEUE_PROCESSES[job_id] = controller


def _unregister_calibration_process_controller(job_id: str) -> None:
    with CALIBRATION_QUEUE_PROCESSES_LOCK:
        CALIBRATION_QUEUE_PROCESSES.pop(job_id, None)


def _active_calibration_process_controllers() -> list[ManagedProcessController]:
    with CALIBRATION_QUEUE_PROCESSES_LOCK:
        return list(CALIBRATION_QUEUE_PROCESSES.values())


def _submission_cleanup_callback(
        config: MediaforceConfig,
        job_payload: dict[str, Any],
) -> Callable[[Future[object]], None]:
    job_id = str(job_payload["job_id"])
    prefix = str(job_payload["prefix"])

    def _callback(future: Future[object]) -> None:
        try:
            escaped_error = future.exception()
        except BaseException as exc:
            escaped_error = exc
        try:
            if escaped_error is not None:
                with open_db(config.paths.db_path) as connection:
                    current = load_job(connection, job_id)
                    if current is not None and str(current.get("status") or "") in {"starting", "running"}:
                        _save_job_state(
                            connection,
                            config,
                            prefix,
                            {
                                **current,
                                "status": "failed",
                                "finished_at": _now_iso(),
                                "error": str(escaped_error),
                            },
                        )
        except Exception:
            LOGGER.exception("Unable to mark escaped calibration job %s failed", job_id)
        finally:
            _mark_calibration_submission_complete(job_id)
            _unregister_calibration_process_controller(job_id)

    return _callback


def _maybe_seed_baseline_policy(
        *,
        config: MediaforceConfig,
        prefix: str,
        action: str,
        user_note: str,
        base_policy: dict[str, Any],
        sample_item: dict[str, Any],
        existing_calibration: dict[str, Any] | None,
        connection: DBClient,
        requested_experiment: dict[str, Any] | None = None,
        latest_failed_sample_job: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    return runtime_maybe_seed_baseline_policy(
        config=config,
        project_root=config.paths.project_root,
        prefix=prefix,
        action=action,
        user_note=user_note,
        base_policy=base_policy,
        sample_item=sample_item,
        existing_calibration=existing_calibration,
        connection=connection,
        requested_experiment=requested_experiment,
        latest_failed_sample_job=latest_failed_sample_job,
    )


def _tuning_advice_payload(
        *,
        tuning: TuningPolicyResponse,
        note: str,
        applied_fragment: dict[str, Any],
) -> dict[str, Any]:
    return runtime_tuning_advice_payload(tuning=tuning, note=note, applied_fragment=applied_fragment)


def _seed_advice_payload(note: str, seed_metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    return runtime_seed_advice_payload(note, seed_metadata)


def _job_seed_metadata(job_payload: dict[str, Any]) -> dict[str, Any] | None:
    return runtime_job_seed_metadata(job_payload)


def _summarize_calibration_result(calibration_payload: dict[str, Any]) -> dict[str, Any]:
    return runtime_summarize_calibration_result(calibration_payload)


def _start_encode_queue_worker(
        config: MediaforceConfig,
) -> SupervisedWorkerHandle:
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_encode_queue_worker_loop,
        kwargs={
            "config_path": config.paths.config_path,
            "stop_event": stop_event,
        },
        name="encode-queue-worker",
    )
    thread.start()
    return SupervisedWorkerHandle(thread=thread, stop_event=stop_event)


def _background_worker_lease(config: MediaforceConfig) -> WorkerLeadershipLease:
    lock_path = config.paths.web_state_dir / "background-workers.lock"
    with BACKGROUND_WORKER_LEASES_LOCK:
        lease = BACKGROUND_WORKER_LEASES.get(lock_path)
        if lease is None:
            lease = WorkerLeadershipLease(lock_path, worker_name="background-workers")
            BACKGROUND_WORKER_LEASES[lock_path] = lease
        return lease


def _acquire_background_worker_leadership(
        config: MediaforceConfig,
) -> WorkerLeadershipLease | None:
    lease = _background_worker_lease(config)
    if lease.acquire():
        return lease
    owner = lease.owner_metadata() or {}
    owner_copy = ", ".join(
        f"{key}={owner[key]}"
        for key in ("pid", "hostname", "cwd", "started_at")
        if owner.get(key) is not None
    )
    if owner_copy:
        LOGGER.warning("Background workers disabled; lock %s is already held by %s.", lease.lock_path, owner_copy)
    else:
        LOGGER.warning("Background workers disabled; lock %s is already held by another process.", lease.lock_path)
    return None


def _controller_host_status_pass(config_path: Path) -> None:
    """This Mac's card and the outage alerts follow saved storage state on their own loop, so a check
    that never returns here cannot stop the storage check that lets work start (#1337)."""
    config = load_config(config_path)
    try:
        refresh_current_machine_host_statuses(config)
    finally:
        record_recovery_alerts(config)


def _controller_storage_worker_loop(*, config_path: Path, stop_event: threading.Event) -> None:
    host_status = threading.Thread(
        target=run_supervised_worker_loop,
        kwargs={
            "process_once_fn": lambda: _controller_host_status_pass(config_path),
            "poll_seconds": 30.0,
            "stop_event": stop_event,
            "logger": LOGGER,
            "failure_message": "This Mac's status check failed; it will retry.",
        },
        name="controller-host-status-worker",
    )
    host_status.start()
    try:
        run_supervised_worker_loop(
            process_once_fn=lambda: process_controller_storage_recovery_once(
                load_config(config_path), stop_event=stop_event,
            ),
            poll_seconds=30.0,
            stop_event=stop_event,
            logger=LOGGER,
            failure_message="Controller storage recovery pass failed; it will retry.",
        )
    finally:
        host_status.join()


def _host_recovery_worker_loop(*, config_path: Path, stop_event: threading.Event) -> None:
    run_supervised_worker_loop(
        process_once_fn=lambda: process_host_recovery_once(
            load_config(config_path), stop_event=stop_event,
        ),
        poll_seconds=30.0,
        stop_event=stop_event,
        logger=LOGGER,
        failure_message="Computer recovery pass failed; it will retry.",
    )


def _refresh_catalog_when_due(config_path: Path) -> None:
    """Start an inventory-only catalog refresh when the last finished one is older than the configured interval."""
    config = load_config(config_path)
    interval = config.catalog_refresh_interval
    if interval is None:
        return
    with open_db(config.paths.db_path) as connection:
        runtime_maybe_schedule_scan(
            connection, config, None,
            replace(_job_runtime_deps(), scan_retry_cooldown=CATALOG_REFRESH_FAILURE_COOLDOWN),
            full_stale_after=interval,
        )


def _catalog_refresh_worker_loop(*, config_path: Path, stop_event: threading.Event) -> None:
    # Startup recovery and the encode queue settle first; a refresh is never urgent.
    if stop_event.wait(CATALOG_REFRESH_POLL_SECONDS):
        return
    run_supervised_worker_loop(
        process_once_fn=lambda: _refresh_catalog_when_due(config_path),
        poll_seconds=CATALOG_REFRESH_POLL_SECONDS,
        stop_event=stop_event,
        logger=LOGGER,
        failure_message="Automatic catalog refresh check failed; it will retry.",
    )


def _start_catalog_refresh_worker(config: MediaforceConfig) -> SupervisedWorkerHandle:
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_catalog_refresh_worker_loop,
        kwargs={"config_path": config.paths.config_path, "stop_event": stop_event},
        name="catalog-refresh-worker",
    )
    thread.start()
    return SupervisedWorkerHandle(thread=thread, stop_event=stop_event)


def _evidence_autostart_worker_loop(
        *,
        config: MediaforceConfig,
        runner: BoundedEvidenceRunner,
        stop_event: threading.Event,
) -> None:
    checked_hosts = False

    def start_when_ready() -> None:
        nonlocal checked_hosts
        if not checked_hosts:
            _refresh_host_status_cache(config)
            checked_hosts = True
        if not stop_event.is_set():
            start_ready_evidence_work(config.paths.db_path, runner)

    run_supervised_worker_loop(
        process_once_fn=start_when_ready,
        poll_seconds=EVIDENCE_AUTOSTART_POLL_SECONDS,
        stop_event=stop_event,
        logger=LOGGER,
        failure_message="Automatic analysis start check failed; it will retry.",
    )


def _start_evidence_autostart_worker(
        config: MediaforceConfig,
        runner: BoundedEvidenceRunner,
) -> SupervisedWorkerHandle:
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_evidence_autostart_worker_loop,
        kwargs={"config": config, "runner": runner, "stop_event": stop_event},
        name="evidence-autostart-worker",
    )
    thread.start()
    return SupervisedWorkerHandle(thread=thread, stop_event=stop_event)


def _start_supervised_worker(
        *,
        name: str,
        process_once_fn: Callable[[], None],
        poll_seconds: float,
        failure_message: str,
        stop_event: threading.Event | None = None,
) -> SupervisedWorkerHandle:
    stop_event = stop_event if stop_event is not None else threading.Event()
    thread = threading.Thread(
        target=run_supervised_worker_loop,
        kwargs={
            "process_once_fn": process_once_fn,
            "poll_seconds": poll_seconds,
            "stop_event": stop_event,
            "logger": LOGGER,
            "failure_message": failure_message,
        },
        name=name,
    )
    thread.start()
    return SupervisedWorkerHandle(thread=thread, stop_event=stop_event)


def _start_controller_storage_worker(config: MediaforceConfig) -> SupervisedWorkerHandle:
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_controller_storage_worker_loop,
        kwargs={"config_path": config.paths.config_path, "stop_event": stop_event},
        name="controller-storage-worker",
    )
    thread.start()
    return SupervisedWorkerHandle(thread=thread, stop_event=stop_event)


def _start_host_recovery_worker(config: MediaforceConfig) -> SupervisedWorkerHandle:
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_host_recovery_worker_loop,
        kwargs={"config_path": config.paths.config_path, "stop_event": stop_event},
        name="host-recovery-worker",
    )
    thread.start()
    return SupervisedWorkerHandle(thread=thread, stop_event=stop_event)


def _start_background_workers(
        config: MediaforceConfig,
        *,
        evidence_runner: BoundedEvidenceRunner | None = None,
        held_files_sweep: Callable[[], None] | None = None,
        kind_seasons_sweep: Callable[[], None] | None = None,
        automatic_publish_sweep: Callable[[threading.Event], None] | None = None,
        sample_remake_sweep: Callable[[], None] | None = None,
) -> BackgroundWorkerRuntime | None:
    from mediaforce.ops.controller_deploy import UpdateAppWatch

    lease = _acquire_background_worker_leadership(config)
    if lease is None:
        return None

    handles: list[SupervisedWorkerHandle] = []
    try:
        if watch := UpdateAppWatch.for_service(config.paths.db_path.parent):
            handles.append(_start_supervised_worker(
                name="update-app-worker", process_once_fn=watch.check, poll_seconds=300,
                failure_message="Mediaforce could not open the app to check for updates. It will try again.",
            ))
        handles.append(_start_controller_storage_worker(config))
        handles.append(_start_host_recovery_worker(config))
        handles.append(_start_calibration_queue_worker(config))
        handles.append(_start_encode_queue_worker(config))
        handles.append(_start_catalog_refresh_worker(config))
        if evidence_runner is not None:
            handles.append(_start_evidence_autostart_worker(config, evidence_runner))
        if automatic_publish_sweep is not None:
            publish_stop_event = threading.Event()
            handles.append(_start_supervised_worker(
                name="automatic-publish-worker",
                process_once_fn=lambda: automatic_publish_sweep(publish_stop_event),
                stop_event=publish_stop_event,
                poll_seconds=ENCODE_QUEUE_POLL_SECONDS,
                failure_message="Automatic file publishing failed; it will retry.",
            ))
        if held_files_sweep is not None:
            handles.append(_start_supervised_worker(
                name="held-files-worker",
                process_once_fn=held_files_sweep,
                poll_seconds=HELD_FILES_POLL_SECONDS,
                failure_message="Joining held files to production failed; it will retry.",
            ))
        if kind_seasons_sweep is not None:
            handles.append(_start_supervised_worker(
                name="kind-seasons-worker",
                process_once_fn=kind_seasons_sweep,
                poll_seconds=HELD_FILES_POLL_SECONDS,
                failure_message="Queueing seasons a kind of content covers failed; it will retry.",
            ))
        if sample_remake_sweep is not None:
            handles.append(_start_supervised_worker(
                name="sample-remake-worker",
                process_once_fn=sample_remake_sweep,
                poll_seconds=SAMPLE_REMAKE_POLL_SECONDS,
                failure_message="Making samples again failed; it will retry.",
            ))
    except BaseException:
        for handle in handles:
            handle.stop()
        for handle in handles:
            handle.join()
        lease.release()
        raise
    return BackgroundWorkerRuntime(lease=lease, handles=tuple(handles))


def _reset_background_worker_leadership_for_tests() -> None:
    with BACKGROUND_WORKER_LEASES_LOCK:
        leases = list(BACKGROUND_WORKER_LEASES.values())
        BACKGROUND_WORKER_LEASES.clear()
    for lease in leases:
        lease.release()


def _sweep_orphaned_encode_processes(config: MediaforceConfig) -> None:
    # Recovery is queue-owned and output-scoped. A host-wide marker/group sweep
    # could end a separate command-line encode or a reader of the same file.
    with open_db(config.paths.db_path) as connection:
        sweep_stopped_remote_encodes(connection, config, _encode_queue_runtime_deps())


def _encode_queue_worker_loop(
        *,
        config_path: Path,
        stop_event: threading.Event,
) -> None:
    runtime_encode_queue_worker_loop(
        config_path=config_path,
        deps=_encode_queue_runtime_deps(),
        stop_event=stop_event,
    )


def _process_encode_queue_once(*, config_path: Path) -> None:
    runtime_process_encode_queue_once(config_path=config_path, deps=_encode_queue_runtime_deps())


def _load_next_runnable_encode_job(
        connection: DBClient, config: MediaforceConfig
) -> dict[str, Any] | None:
    return runtime_load_next_runnable_encode_job(connection, config, _encode_queue_runtime_deps())


def _unregister_encode_process_controller(
        job_id: str,
        controller: ManagedProcessController,
) -> None:
    with ENCODE_QUEUE_PROCESSES_LOCK:
        if ENCODE_QUEUE_PROCESSES.get(job_id) is controller:
            ENCODE_QUEUE_PROCESSES.pop(job_id, None)


def _live_encode_job_controller(job_id: str) -> ManagedProcessController | None:
    with ENCODE_QUEUE_THREADS_CONDITION:
        thread = ENCODE_QUEUE_THREADS.get(job_id)
        if thread is None or not thread.is_alive():
            return None
    with ENCODE_QUEUE_PROCESSES_LOCK:
        return ENCODE_QUEUE_PROCESSES.get(job_id)


def _active_encode_process_controllers() -> list[ManagedProcessController]:
    with ENCODE_QUEUE_PROCESSES_LOCK:
        return list(ENCODE_QUEUE_PROCESSES.values())


def _start_registered_encode_queue_thread(
        job_id: str,
        thread: threading.Thread,
        controller: ManagedProcessController,
) -> None:
    with ENCODE_QUEUE_THREADS_CONDITION:
        existing = ENCODE_QUEUE_THREADS.get(job_id)
        if existing is not None and existing.is_alive():
            raise RuntimeError(f"Encode queue job {job_id} is already running")
        ENCODE_QUEUE_THREADS[job_id] = thread
        with ENCODE_QUEUE_PROCESSES_LOCK:
            ENCODE_QUEUE_PROCESSES[job_id] = controller
        try:
            thread.start()
        except BaseException:
            if ENCODE_QUEUE_THREADS.get(job_id) is thread:
                ENCODE_QUEUE_THREADS.pop(job_id, None)
            _unregister_encode_process_controller(job_id, controller)
            ENCODE_QUEUE_THREADS_CONDITION.notify_all()
            raise


def _unregister_encode_queue_thread(
        job_id: str,
        thread: threading.Thread,
) -> None:
    with ENCODE_QUEUE_THREADS_CONDITION:
        if ENCODE_QUEUE_THREADS.get(job_id) is thread:
            ENCODE_QUEUE_THREADS.pop(job_id, None)
            ENCODE_QUEUE_THREADS_CONDITION.notify_all()


def _wait_for_encode_queue_threads() -> None:
    with ENCODE_QUEUE_THREADS_CONDITION:
        while True:
            finished_job_ids = [
                job_id
                for job_id, thread in ENCODE_QUEUE_THREADS.items()
                if not thread.is_alive()
            ]
            for job_id in finished_job_ids:
                ENCODE_QUEUE_THREADS.pop(job_id, None)
            if not ENCODE_QUEUE_THREADS:
                return
            ENCODE_QUEUE_THREADS_CONDITION.wait()


def _cancel_active_encode_processes(error: ProcessCancelledError | None = None) -> None:
    for controller in _active_encode_process_controllers():
        controller.cancel(error)
    ENCODE_QUEUE_PROCESS.cancel(error)


def _cancel_encode_processes_for_shutdown() -> None:
    # The next start queues these episodes again once their earlier encodes are confirmed ended;
    # an owner's Stop uses the plain cancel and stays stopped.
    _cancel_active_encode_processes(ControllerShutdownCancelledError("Mediaforce is shutting down."))


def _dispatch_encode_job(*, config_path: Path, job_id: str) -> None:
    controller = ManagedProcessController()
    thread = threading.Thread(
        target=_run_encode_job,
        kwargs={"config_path": config_path, "job_id": job_id, "process_controller": controller},
        name=f"encode-job-{job_id}",
    )
    _start_registered_encode_queue_thread(job_id, thread, controller)


def _run_encode_job(
        *,
        config_path: Path,
        job_id: str,
        process_controller: ManagedProcessController | None = None,
) -> None:
    if process_controller is None:
        controller = ManagedProcessController()
    else:
        controller = process_controller
    try:
        runtime_run_encode_job(
            config_path=config_path,
            job_id=job_id,
            process_controller=controller,
            deps=_encode_queue_runtime_deps(),
        )
    finally:
        if process_controller is not None:
            _unregister_encode_process_controller(job_id, controller)
        _unregister_encode_queue_thread(job_id, threading.current_thread())


def _run_periodic_cleanup(
        config: MediaforceConfig,
        cleanup_lock: threading.Lock,
        *,
        shutdown_event: threading.Event | None = None,
) -> None:
    if shutdown_event is not None and shutdown_event.is_set():
        return
    if not cleanup_lock.acquire(blocking=False):
        return
    if shutdown_event is not None and shutdown_event.is_set():
        cleanup_lock.release()
        return
    thread = threading.Thread(
        target=_run_periodic_cleanup_task,
        args=(config, cleanup_lock),
        name="mediaforce-periodic-cleanup",
    )
    with PERIODIC_CLEANUP_THREADS_CONDITION:
        PERIODIC_CLEANUP_THREADS.add(thread)
        try:
            thread.start()
        except BaseException:
            PERIODIC_CLEANUP_THREADS.discard(thread)
            PERIODIC_CLEANUP_THREADS_CONDITION.notify_all()
            cleanup_lock.release()
            raise


def _run_periodic_cleanup_task(config: MediaforceConfig, cleanup_lock: threading.Lock) -> None:
    try:
        purge_transient_artifacts(config)
    finally:
        cleanup_lock.release()
        with PERIODIC_CLEANUP_THREADS_CONDITION:
            PERIODIC_CLEANUP_THREADS.discard(threading.current_thread())
            PERIODIC_CLEANUP_THREADS_CONDITION.notify_all()


def _wait_for_periodic_cleanup_threads() -> None:
    with PERIODIC_CLEANUP_THREADS_CONDITION:
        while True:
            finished_threads = {
                thread
                for thread in PERIODIC_CLEANUP_THREADS
                if not thread.is_alive()
            }
            PERIODIC_CLEANUP_THREADS.difference_update(finished_threads)
            if not PERIODIC_CLEANUP_THREADS:
                return
            PERIODIC_CLEANUP_THREADS_CONDITION.wait()


def _snapshot_staged_artifact(connection: DBClient, library_item_id: int) -> dict[str, Any] | None:
    return runtime_snapshot_staged_artifact(connection, library_item_id, CALIBRATION_STAGED_ARTIFACT_COLUMNS)


def _restore_staged_artifact(
        connection: DBClient, library_item_id: int, snapshot: dict[str, Any] | None
) -> None:
    runtime_restore_staged_artifact(connection, library_item_id, snapshot, CALIBRATION_STAGED_ARTIFACT_COLUMNS)


def _remove_path(path: Path | None) -> None:
    runtime_remove_path(path)


def _start_scan_job_thread(
        *,
        config_path: Path,
        prefix: str | None,
        job_id: str,
        process_controller: ManagedProcessController,
) -> None:
    thread = threading.Thread(
        target=_run_scan_job,
        kwargs={
            "config_path": config_path,
            "prefix": prefix,
            "job_id": job_id,
            "process_controller": process_controller,
        },
        name=f"scan-job-{job_id}",
    )
    with SCAN_JOB_THREADS_CONDITION:
        existing = SCAN_JOB_THREADS.get(job_id)
        if existing is not None and existing.is_alive():
            raise RuntimeError(f"Scan job {job_id} is already running")
        SCAN_JOB_THREADS[job_id] = thread
        SCAN_JOB_PROCESS_CONTROLLERS[job_id] = process_controller
        try:
            thread.start()
        except BaseException:
            SCAN_JOB_THREADS.pop(job_id, None)
            SCAN_JOB_PROCESS_CONTROLLERS.pop(job_id, None)
            SCAN_JOB_THREADS_CONDITION.notify_all()
            raise


def _unregister_scan_job_thread(
        job_id: str,
        thread: threading.Thread,
        process_controller: ManagedProcessController,
) -> None:
    with SCAN_JOB_THREADS_CONDITION:
        if (
            SCAN_JOB_THREADS.get(job_id) is thread
            and SCAN_JOB_PROCESS_CONTROLLERS.get(job_id) is process_controller
        ):
            SCAN_JOB_THREADS.pop(job_id, None)
            SCAN_JOB_PROCESS_CONTROLLERS.pop(job_id, None)
            SCAN_JOB_THREADS_CONDITION.notify_all()


def _cancel_active_scan_processes() -> None:
    with SCAN_JOB_THREADS_CONDITION:
        controllers = tuple(SCAN_JOB_PROCESS_CONTROLLERS.items())
    for job_id, controller in controllers:
        try:
            controller.cancel()
        except Exception:
            LOGGER.exception("Unable to cancel active scan job %s", job_id)


def _wait_for_scan_job_threads(
        *,
        grace_seconds: float = SCAN_SHUTDOWN_GRACE_SECONDS,
        terminate_process: Callable[[int], None] | None = None,
) -> None:
    deadline = monotonic() + max(0.0, grace_seconds)
    with SCAN_JOB_THREADS_CONDITION:
        while True:
            finished_job_ids = [
                job_id
                for job_id, thread in SCAN_JOB_THREADS.items()
                if not thread.is_alive()
            ]
            for job_id in finished_job_ids:
                SCAN_JOB_THREADS.pop(job_id, None)
                SCAN_JOB_PROCESS_CONTROLLERS.pop(job_id, None)
            if not SCAN_JOB_THREADS:
                return
            remaining = deadline - monotonic()
            if remaining <= 0:
                stuck_job_ids = tuple(sorted(SCAN_JOB_THREADS))
                break
            SCAN_JOB_THREADS_CONDITION.wait(timeout=min(remaining, 0.25))
    _force_terminate_stuck_scan_shutdown(
        stuck_job_ids,
        terminate_process=terminate_process,
    )


def _force_terminate_stuck_scan_shutdown(
        job_ids: tuple[str, ...],
        *,
        terminate_process: Callable[[int], None] | None,
) -> None:
    LOGGER.critical(
        "Scan shutdown grace expired with live scan threads still registered: %s. "
        "Forcing process exit before releasing the runtime lease; startup repair will mark stale scan state failed.",
        ", ".join(job_ids),
    )
    if terminate_process is None:
        terminate_process = os._exit
    terminate_process(SCAN_FORCED_SHUTDOWN_EXIT_CODE)
    raise RuntimeError("Scan shutdown terminator returned without stopping the process.")


def _run_scan_job(
        *,
        config_path: Path,
        prefix: str | None,
        job_id: str,
        process_controller: ManagedProcessController,
) -> None:
    try:
        runtime_run_scan_job(
            config_path=config_path,
            prefix=prefix,
            job_id=job_id,
            process_controller=process_controller,
            deps=_job_runtime_deps(),
        )
    finally:
        _unregister_scan_job_thread(
            job_id,
            threading.current_thread(),
            process_controller,
        )


def _run_calibration_job(
        *,
        config_path: Path,
        prefix: str,
        action: str,
        host_data: dict[str, Any],
        notes: str,
        policy: dict[str, Any],
        job_id: str,
        seed_metadata: dict[str, Any] | None,
        process_controller: ManagedProcessController,
) -> None:
    runtime_run_calibration_job(
        config_path=config_path,
        prefix=prefix,
        action=action,
        host_data=host_data,
        notes=notes,
        policy=policy,
        job_id=job_id,
        seed_metadata=seed_metadata,
        process_controller=process_controller,
        deps=_calibration_run_deps(),
    )


def _run_sampled_calibration(
        *,
        config: MediaforceConfig,
        prefix: str,
        action: str,
        host_data: dict[str, Any],
        notes: str,
        policy: dict[str, Any],
        seed_metadata: dict[str, Any] | None,
        sample_item: dict[str, Any],
        calibration_run_id: str,
        process_controller: ManagedProcessController,
        source_path_override: Path | None = None,
) -> tuple[dict[str, Any], Path | None]:
    return runtime_run_sampled_calibration(
        config=config,
        prefix=prefix,
        action=action,
        host_data=host_data,
        notes=notes,
        policy=policy,
        seed_metadata=seed_metadata,
        sample_item=sample_item,
        calibration_run_id=calibration_run_id,
        process_controller=process_controller,
        deps=_calibration_run_deps(),
        source_path_override=source_path_override,
    )


def _folder_display_policy(
        *,
        sample_item: dict[str, Any],
        calibration: dict[str, Any] | None,
        pending_proposal: dict[str, Any] | None,
        summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if calibration:
        calibration_policy = object_dict(calibration.get("policy"))
        if calibration_policy:
            return calibration_policy
    proposal = object_dict(pending_proposal)
    preview_policy = object_dict(proposal.get("preview_policy"))
    if preview_policy:
        return preview_policy
    current_policy = object_dict(proposal.get("current_policy"))
    if current_policy:
        return current_policy
    live_policy = object_dict(object_dict(summary).get("resolved_policy"))
    if live_policy:
        return live_policy
    return object_dict(sample_item.get("resolved_policy"))


def _list_library_detail_cards(
        config: MediaforceConfig, connection: DBClient, *, window_summary: bool = False,
        deadlines: list[datetime] | None = None, now: datetime | None = None,
) -> list[FolderCard]:
    tv_roots = {
        root
        for root, library_type in config.library_type_map.items()
        if library_type == "tv"
    }
    if not tv_roots:
        return []
    decisions = project_candidates(connection, config, prefixes=sorted(tv_roots), now=now)
    if deadlines is not None and (hold_deadline := candidate_hold_deadline(decisions)) is not None:
        deadlines.append(hold_deadline)
    return _folder_cards_for_group(
        config,
        connection,
        folder_group=_season_group_by_folder(config.library_type_map),
        minimum_recommended_savings_bytes=None,
        media_roots=tv_roots,
        window_summary=window_summary,
        candidate_decisions=decisions,
    )


def _season_group_by_folder(library_types: Mapping[str, str]) -> Callable[[str], tuple[str, str, str, str] | None]:
    """A file's TV season group, worked out once per folder, since only the folder decides it."""
    groups: dict[str, tuple[str, str, str, str] | None] = {}

    def folder_group(rel_path: str) -> tuple[str, str, str, str] | None:
        folder, _separator, name = rel_path.rpartition("/")
        # A path ending in a slash or "." names its folder itself, so it does not share the folder's answer.
        if name.strip() in {"", "."}:
            return _tv_season_folder_group(rel_path, library_types=library_types)
        if folder not in groups:
            groups[folder] = _tv_season_folder_group(rel_path, library_types=library_types)
        return groups[folder]

    return folder_group


def _folder_cards_for_group(
        config: MediaforceConfig,
        connection: DBClient,
        *,
        folder_group: Any,
        minimum_recommended_savings_bytes: int | None = MIN_RECOMMENDED_SAVINGS_BYTES,
        rel_path_root: str | None = None,
        media_roots: set[str] | None = None,
        candidate_decisions: list[CandidateDecision] | None = None,
        restrict_to_candidate_items: bool = False,
        include_lifecycle: bool = True,
        include_workflow_states: bool = True,
        window_summary: bool = False,
) -> list[FolderCard]:
    needs_attention_badges: dict[str, dict[str, str | None]] | None = None
    calibration_job_badges: dict[str, dict[str, str | None]] | None = None

    def review_badge_for_prefix(prefix: str) -> dict[str, str | None]:
        nonlocal calibration_job_badges, needs_attention_badges
        if needs_attention_badges is None:
            needs_attention_badges = _folder_needs_attention_badges(connection)
        if calibration_job_badges is None:
            calibration_job_badges = _folder_calibration_job_badges(connection, include_source=True)
        badge = _folder_review_badge(
            config,
            prefix,
            needs_attention_badges=needs_attention_badges,
            calibration_job_badges=calibration_job_badges,
        )
        if prefix in needs_attention_badges:
            return badge
        return {"source": "sample_review", **badge}

    cards = list_folder_cards(
        connection,
        config=config,
        minimum_recommended_savings_bytes=minimum_recommended_savings_bytes,
        folder_group=folder_group,
        age_days=_age_days,
        estimate_savings_bytes=_estimate_savings_bytes,
        review_badge_for_prefix=review_badge_for_prefix,
        rel_path_root=rel_path_root,
        media_roots=media_roots,
        candidate_decisions=candidate_decisions,
        restrict_to_candidate_items=restrict_to_candidate_items,
        include_lifecycle=include_lifecycle,
        include_workflow_states=include_workflow_states,
        window_summary=window_summary,
        approved_output_bytes=approved_output_sizes(config, _load_calibration_state),
    )
    if not include_workflow_states and not include_lifecycle:
        return cards
    return _attach_page_states(connection, config, _attach_media_scopes(connection, config, cards))


def _page_state_sources() -> PageStateSources:
    return PageStateSources(load_calibration_state=_load_calibration_state, load_advice_state=_load_advice_state)


def _attach_page_states(
        connection: DBClient,
        config: MediaforceConfig,
        cards: list[FolderCard],
) -> list[FolderCard]:
    """Give each TV card with a workflow state the page state its folder page leads with."""
    tv_cards = [
        card
        for card in cards
        if card.workflow_state is not None and (card.media_scope or {}).get("domain") == "tv"
    ]
    if not tv_cards:
        return cards
    states = card_page_states(
        connection,
        config,
        [(card.prefix, card.workflow_state, card.lifecycle) for card in tv_cards],
        _page_state_sources(),
    )
    for card in tv_cards:
        card.page_state = states.get(card.prefix)
    return cards


def _attach_media_scopes(
        connection: DBClient,
        config: MediaforceConfig,
        cards: list[FolderCard],
) -> list[FolderCard]:
    missing_cards = [card for card in cards if card.media_scope is None]
    if not missing_cards:
        return cards
    scopes = resolve_media_scopes(
        connection,
        [card.prefix for card in missing_cards],
        library_types=config.library_type_map,
    )
    for card, scope in zip(missing_cards, scopes, strict=True):
        card.media_scope = scope.to_payload()
    return cards


def _folder_badge_prefix(raw_prefix: Any) -> str:
    return raw_prefix.strip().strip("/") if isinstance(raw_prefix, str) else ""


def _folder_needs_attention_badges(connection: DBClient) -> dict[str, dict[str, str | None]]:
    rows = connection.execute(
        select(
            encode_jobs.c.job_id,
            encode_jobs.c.prefix,
            encode_jobs.c.status,
            encode_jobs.c.error,
            encode_jobs.c.waiting_reason,
            encode_jobs.c.progress_json,
        )
        .where(encode_jobs.c.job_kind.in_(DISPLAY_ENCODE_JOB_KINDS))
        .order_by(encode_jobs.c.prefix.asc(), encode_jobs.c.created_at.desc(), literal_column("rowid").desc())
    ).mappings().fetchall()
    badges: dict[str, dict[str, str | None]] = {}
    seen_prefixes: set[str] = set()
    attention_jobs: list[dict[str, Any]] = []
    for row in rows:
        prefix = _folder_badge_prefix(row["prefix"])
        if not prefix or prefix in seen_prefixes:
            continue
        seen_prefixes.add(prefix)
        groups = unfinished_breakdown_groups(row["progress_json"])
        # A folder still working keeps its badge when some of its files already need the owner.
        if str(row["status"] or "") != "needs_attention" and not any(group.get("needs_owner") for group in groups):
            continue
        attention_jobs.append({"job_id": str(row["job_id"]), "prefix": prefix})
        badges[prefix] = {
            "label": "Needs attention",
            "tone": "warning",
            "detail": (
                unfinished_breakdown_summary(groups)
                or plain_failure_summary(row["error"], waiting_reason=row["waiting_reason"])
            ),
        }
    counts = encode_job_attention_counts(connection, attention_jobs) if attention_jobs else {}
    for job in attention_jobs:
        current = counts.get(str(job["job_id"]))
        if current is None:
            continue
        prefix = str(job["prefix"])
        if sum(current.values()) == 0:
            del badges[prefix]
        else:
            badges[prefix]["detail"] = unfinished_items_summary(current)
    return badges


def _folder_calibration_job_badges(connection: DBClient, *, include_source: bool = False) -> dict[str, dict[str, str | None]]:
    rows = connection.execute(
        select(
            calibration_jobs_table.c.prefix,
            calibration_jobs_table.c.status,
            calibration_jobs_table.c.lane,
            calibration_jobs_table.c.error,
        )
        .order_by(
            calibration_jobs_table.c.prefix.asc(),
            calibration_jobs_table.c.created_at.desc(),
            literal_column("rowid").desc(),
        )
    ).mappings().fetchall()
    badges: dict[str, dict[str, str | None]] = {}
    seen_prefixes: set[str] = set()
    for row in rows:
        prefix = _folder_badge_prefix(row["prefix"])
        if not prefix or prefix in seen_prefixes:
            continue
        seen_prefixes.add(prefix)
        badge = _calibration_job_badge(
            status=str(row["status"] or ""),
            lane=str(row["lane"] or "sample"),
            error=row["error"],
        )
        if badge is not None:
            if include_source and row["status"] in {"queued", "running"}:
                badge["source"] = "automatic_sample"
            badges[prefix] = badge
    return badges


def _calibration_job_badge(*, status: str, lane: str, error: Any) -> dict[str, str | None] | None:
    mode = "full" if lane == "full" else "sample"
    if status == "running":
        return {
            "label": "Proof running" if mode == "full" else "Sample running",
            "tone": "attention",
            "detail": "Compressing a whole file to check the result." if mode == "full" else "Making a sample now.",
        }
    if status == "queued":
        return {
            "label": "Proof queued" if mode == "full" else "Sample queued",
            "tone": "attention",
            "detail": "Waiting for a free computer.",
        }
    if status == "pending_review":
        return {"label": "Review pending", "tone": "attention", "detail": None}
    if status == "failed":
        return {
            "label": "Proof failed" if mode == "full" else "Sample failed",
            "tone": "warning",
            "detail": plain_failure_summary(error),
        }
    if status == "stopped":
        return {
            "label": "Proof stopped" if mode == "full" else "Sample stopped",
            "tone": "warning",
            "detail": plain_failure_summary(error),
        }
    return None


def _folder_review_badge(
        config: MediaforceConfig,
        prefix: str,
        connection: DBClient | None = None,
        needs_attention_badges: dict[str, dict[str, str | None]] | None = None,
        calibration_job_badges: dict[str, dict[str, str | None]] | None = None,
) -> dict[str, str | None]:
    if needs_attention_badges is None and connection is not None:
        needs_attention_badges = _folder_needs_attention_badges(connection)
    if needs_attention_badges is not None and (badge := needs_attention_badges.get(prefix)) is not None:
        return badge

    if calibration_job_badges is not None:
        badge = calibration_job_badges.get(prefix)
        if badge is not None:
            return badge
    elif connection is not None:
        calibration_job = _load_job_state(connection, config, prefix)
        if calibration_job is not None:
            badge = _calibration_job_badge(
                status=str(calibration_job.get("status") or ""),
                lane=str(calibration_job.get("lane") or calibration_job.get("mode") or "sample"),
                error=calibration_job.get("error"),
            )
            if badge is not None:
                return badge

    if _load_pending_proposal(config, prefix) is not None:
        return {
            "label": "Sample plan ready",
            "tone": "attention",
            "detail": "A sample plan is waiting for review.",
        }

    calibration = _load_calibration_state(config, prefix)
    if calibration is None:
        return {"label": None, "tone": None}

    review_gate = _review_gate(calibration)
    if review_gate.get("status") == "accepted":
        return {"label": "Approved draft", "tone": "ok"}

    if bool(calibration.get("browser_review_ready")):
        return {"label": "Ready to review", "tone": "attention"}

    if bool(calibration.get("review_media_ready")):
        return {"label": "Refresh review", "tone": "warning"}

    if str(calibration.get("mode") or "sample") == "sample":
        return {"label": "Sample needs rerun", "tone": "warning"}

    return {"label": None, "tone": None}


def _folder_group(
        rel_path: str,
        *,
        library_types: Mapping[str, str] | None = None,
) -> tuple[str, str, str, str] | None:
    scope = media_group_scope_for_rel_path(rel_path, library_types=library_types)
    return scope.group_tuple() if scope is not None else None


def _movie_folder_group(
        rel_path: str,
        *,
        library_types: Mapping[str, str] | None = None,
) -> tuple[str, str, str, str] | None:
    scope = media_group_scope_for_rel_path(rel_path, library_types=library_types)
    if scope is None or scope.domain != "movie":
        return None
    return scope.group_tuple()


def _tv_season_folder_group(
        rel_path: str,
        *,
        library_types: Mapping[str, str] | None = None,
) -> tuple[str, str, str, str] | None:
    scope = media_group_scope_for_rel_path(rel_path, library_types=library_types)
    if scope is None or scope.kind != "tv_season":
        return None
    return scope.group_tuple()


def _estimate_savings_bytes(*, size_bytes: int, video_codec: str, audio_summary_json: str) -> int:
    video_ratio = {
        "h264": 0.42,
        "mpeg4": 0.4,
        "vc1": 0.36,
        "hevc": 0.16,
        "h265": 0.16,
        "av1": 0.03,
    }.get(video_codec.lower(), 0.2)
    audio_ratio = 0.0
    try:
        audio_tracks = json.loads(audio_summary_json)
    except json.JSONDecodeError:
        audio_tracks = []
    for track in audio_tracks:
        codec_name = str(track.get("codec_name") or "").lower()
        channels = int(track.get("channels") or 0)
        if codec_name in {"dts", "dtshd", "truehd", "flac", "pcm_s16le", "pcm_s24le"}:
            audio_ratio += 0.05 if channels >= 6 else 0.025
        elif codec_name in {"ac3", "eac3"}:
            audio_ratio += 0.025 if channels >= 6 else 0.012
    total_ratio = min(video_ratio + audio_ratio, 0.7)
    return int(size_bytes * total_ratio)


@lru_cache(maxsize=4096)
def _age_days(source_path: str) -> float:
    try:
        stat_result = Path(source_path).stat()
    except OSError:
        return 0.0
    created_at = getattr(stat_result, "st_birthtime", None)
    if created_at is None:
        created_at = stat_result.st_mtime
    age_seconds = max(datetime.now(tz=UTC).timestamp() - float(created_at), 0.0)
    return age_seconds / 86400.0



def recover_startup(config: MediaforceConfig) -> None:
    with open_db(config.paths.db_path) as connection:
        try:
            backfill_result = backfill_quality_search_observations(
                connection,
                as_of=datetime.now(UTC),
            )
            connection.commit()
            if backfill_result.inserted:
                LOGGER.info(
                    "Backfilled %s accepted quality-search observations.",
                    backfill_result.inserted,
                )
        except Exception:
            connection.rollback()
            LOGGER.exception("Quality-search observation backfill failed; it will retry at next startup.")
        repaired_host_rows = repair_persisted_encode_job_hosts(connection)
        if repaired_host_rows:
            LOGGER.warning("Repaired %s persisted encode job host payloads.", repaired_host_rows)
        ensure_queue_state(connection, updated_at=_now_iso())
        ensure_background_work_state(connection, updated_at=_now_iso())
        ensure_evidence_queue_state(connection, updated_at=_now_iso())
        repaired_scan_rows = _repair_stale_scan_runs(connection, config)
        if repaired_scan_rows:
            LOGGER.warning("Repaired %s interrupted scan runs.", repaired_scan_rows)
        _recover_calibration_jobs(connection, config)
        if reconcile_unfinished_put_backs(connection):
            LOGGER.error("An interrupted put-back left files Mediaforce cannot place; see source_moves.")
        resolved_review_rows = reconcile_pending_review_samples(
            connection,
            config,
            load_calibration_state=_load_calibration_state,
            review_gate=_review_gate,
            updated_at=_now_iso(),
        )
        if resolved_review_rows:
            LOGGER.info(
                "Resolved %s stale calibration review rows during startup.",
                resolved_review_rows,
            )
        _recover_encode_queue(connection, config)
