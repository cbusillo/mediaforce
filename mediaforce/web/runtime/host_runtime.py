import json
import subprocess
import time
from dataclasses import asdict
from datetime import UTC, datetime
from collections.abc import Callable
from typing import Any

from sqlalchemy import Select, func, null, select

from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient
from mediaforce.core.db_tables import encode_jobs
from mediaforce.core.type_defs import float_value, object_dict
from mediaforce.encoding.encode_queue import RUNNABLE_ENCODE_JOB_KINDS
from mediaforce.web.runtime.controller_storage_recovery import controller_storage_admission_issue
from mediaforce.web.runtime.host_recovery import (
    host_absence_state, host_recovery_snapshot, retry_host_connection, status_with_connection_history,
)
from mediaforce.web.runtime.host_status import publish_host_status
from mediaforce.hosts.transport import REQUEST_FULL_WAKE_SHELL_LINE
from mediaforce.remote import HostReadinessError, HostStatus, collect_host_statuses, host_status_targets_current_machine, \
    normalize_host_media_access, remote_mount_recovery_supported, run_host_lifecycle_command, run_remote_command


SAMPLE_HOST_OUTSIDE_WINDOW_DETAIL = "Outside its work window"
_FULL_WAKE_REQUEST_TIMEOUT_SECONDS = 20


def _progress_float(job: dict[str, Any], key: str) -> float:
    return float_value(object_dict(job.get("progress")).get(key))


def unavailable_host_error_message(status: HostStatus | None) -> str:
    detail = status.detail if status is not None else None
    if detail:
        return detail
    if status is not None and status.message:
        return status.message
    return "This computer isn't available."


def lifecycle_command_error_detail(result: subprocess.CompletedProcess[str], default_message: str) -> str:
    return result.stderr.strip() or result.stdout.strip() or default_message


def host_runtime_rows(
        connection: DBClient,
        config: MediaforceConfig,
        *,
        safe_collect_statuses: Any,
        encode_queue_schedule_profiles: Any,
        host_max_parallel_encodes: Any,
        host_schedule_profile_key: Any,
        evaluate_encode_schedule_transition: Any,
        format_eta_seconds: Any,
        default_host_schedule_profile: str,
        now: datetime | None = None,
        include_progress: bool = True,
) -> list[dict[str, Any]]:
    statuses = safe_collect_statuses(config)
    running_jobs = running_encode_jobs_for_hosts(connection, format_eta_seconds=format_eta_seconds, include_progress=include_progress)
    running_counts = running_encode_counts_by_host(connection)
    profiles = encode_queue_schedule_profiles(config)
    recovery = host_recovery_snapshot(config)["hosts"]
    rows: list[dict[str, Any]] = []
    current_time = now or datetime.now(UTC)
    for checked in statuses:
        history = object_dict(recovery.get(checked.key))
        status = status_with_connection_history(checked, history)
        host_config = host_config_for_key(config, status.key)
        storage_recovery_available = remote_mount_recovery_supported(config, host_config, status)
        capabilities = {capability.lower() for capability in status.capabilities}
        raw_allowed_libraries = host_config.get("allowed_libraries")
        allowed_libraries = [
            str(value)
            for value in raw_allowed_libraries
            if isinstance(value, str)
        ] if isinstance(raw_allowed_libraries, list) else []
        media_access = normalize_host_media_access(host_config.get("media_access"))
        host_source_roots = (
            config.explicit_source_root_map_for_host(host_config)
            if media_access == "stream"
            else config.source_root_map_for_host(host_config)
        )
        merged_source_roots = {key: str(path) for key, path in host_source_roots.items()}
        runtime_host_payload = {
            "host": str(host_config.get("host") or status.key),
            "start_command": str(host_config.get("start_command") or ""),
            "stop_command": str(host_config.get("stop_command") or ""),
            "start_timeout_seconds": host_lifecycle_start_timeout_seconds(host_config),
            "media_access": media_access,
            "allowed_libraries": allowed_libraries,
            "source_roots": merged_source_roots,
            "staging_root": str(host_config.get("staging_root") or "").strip() or None,
            "scratch_root": str(host_config.get("scratch_root") or "").strip() or None,
            "storage_recovery_available": storage_recovery_available,
        }
        max_parallel_encodes = host_max_parallel_encodes(host_config)
        schedule_profile = host_schedule_profile_key(host_config)
        policy = object_dict(profiles.get(schedule_profile) or profiles[default_host_schedule_profile])
        active_encode_count = running_counts.get(status.key, 0)
        status_payload = asdict(status)
        probe_available = status.probe_available if status.probe_available is not None else status.available
        schedule_transition = evaluate_encode_schedule_transition(
            policy,
            now=current_time,
            host_payload=status_payload,
        )
        schedule_open = schedule_transition.is_open
        encode_capable = "encode_queue" in capabilities
        queue_active = status.available and encode_capable and schedule_open and active_encode_count < max_parallel_encodes
        host_running_jobs = [job for job in running_jobs if str(job.get("host_key") or "") == status.key]
        active_probe_degraded = bool(active_encode_count > 0 and not probe_available and host_running_jobs)
        if active_probe_degraded:
            active_reason = "checking again after the current compression"
        elif not status.available:
            active_reason = (
                "shared storage is reconnecting in the background"
                if storage_recovery_available
                else status.message
            )
        elif not encode_capable:
            active_reason = "not set up to compress"
        elif str(policy.get("mode") or "anytime") == "never":
            active_reason = "work schedule is off"
        elif not schedule_open:
            active_reason = ""
        elif active_encode_count >= max_parallel_encodes:
            active_reason = "already compressing as much as it can"
        else:
            active_reason = ""
        host_eta_seconds = _host_eta_seconds(host_running_jobs)
        host_speed = sum(_progress_float(job, "speed") for job in host_running_jobs)
        if active_probe_degraded:
            status_payload = {
                **status_payload,
                "probe_available": False,
                "probe_message": status.message,
                "probe_issues": list(status.issues),
                "available": True,
                "message": "Compressing now; Mediaforce checks this computer again afterwards",
                "issues": [],
            }
        else:
            status_payload = {
                **status_payload,
                "probe_available": probe_available,
                "probe_message": status.message,
                "probe_issues": list(status.issues),
            }
            if storage_recovery_available:
                status_payload["message"] = "Storage is reconnecting in the background"
            if not status.available and history.get("status") == "action_required" and history.get("reason"):
                # Background reconnects stopped for something only someone at that computer can do.
                status_payload["message"] = active_reason = str(history["reason"])
        controller_issue = controller_storage_admission_issue(config, host_config)
        if controller_issue:
            queue_active = False
            active_reason = controller_issue
            if not active_encode_count and (status.available or probe_available):
                status_payload["message"] = controller_issue
        rows.append(
            {
                **status_payload,
                **runtime_host_payload,
                "schedule_profile": schedule_profile,
                "finish_current_file": policy.get("finish_current_file") is True,
                **schedule_transition.to_payload(),
                "max_parallel_encodes": max_parallel_encodes,
                "active_encode_count": active_encode_count,
                "running_jobs": host_running_jobs,
                "telemetry": {
                    "aggregate_speed": host_speed or None,
                    "eta_seconds": host_eta_seconds,
                    "eta_copy": format_eta_seconds(host_eta_seconds),
                },
                "queue_active": queue_active,
                "active_flag": _host_active_flag(active_encode_count=active_encode_count, queue_active=queue_active),
                "active_reason": active_reason,
                "controller_storage_issue": controller_issue,
                "recovery": host_recovery_row(history),
            }
        )
    return rows


def _host_active_flag(*, active_encode_count: int, queue_active: bool) -> str:
    """A computer running work is busy, even when it has no free slot for more."""
    if active_encode_count > 0:
        return "busy"
    return "active" if queue_active else "idle"


def _host_eta_seconds(host_running_jobs: list[dict[str, Any]]) -> float | None:
    """The computer's estimate is known only when every item it is running has one."""
    if not host_running_jobs:
        return None
    if any(object_dict(job.get("progress")).get("eta_seconds") is None for job in host_running_jobs):
        return None
    host_speed = sum(_progress_float(job, "speed") for job in host_running_jobs)
    host_remaining_duration_seconds = sum(
        _progress_float(job, "remaining_duration_seconds") for job in host_running_jobs
    )
    if host_speed <= 0 or host_remaining_duration_seconds <= 0:
        return None
    return host_remaining_duration_seconds / host_speed


def host_recovery_row(record: object) -> dict[str, Any] | None:
    """The background reconnect state a computer card shows, read from host-recovery.json."""
    state = object_dict(record)
    if not state:
        return None
    return {
        "status": state.get("status"),
        "absence_state": host_absence_state(state),
        "reason": state.get("reason"),
        "first_failure_at": state.get("first_failure_at"),
        "last_check_at": state.get("last_check_at"),
        "next_retry_at": state.get("next_retry_at"),
        "failure_count": state.get("failure_count"),
    }


def running_encode_counts_by_host(connection: DBClient) -> dict[str, int]:
    return _running_encode_counts_by_host(connection, running_jobs=None)


def _running_encode_counts_by_host(
        connection: DBClient,
        *,
        running_jobs: list[dict[str, Any]] | None,
) -> dict[str, int]:
    if running_jobs is not None:
        counts: dict[str, int] = {}
        for job in running_jobs:
            host_key = str(job.get("host_key") or "").strip()
            if not host_key:
                continue
            counts[host_key] = counts.get(host_key, 0) + 1
        return counts

    counts: dict[str, int] = {}
    rows = connection.execute(
        select(_running_job_host_key_sql().label("host_key"), func.count().label("job_count"))
        .where(encode_jobs.c.status == "running")
        .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
        .group_by(_running_job_host_key_sql())
    ).mappings().fetchall()
    for row in rows:
        host_key = f"{row['host_key'] or ''}".strip()
        if not host_key:
            continue
        counts[host_key] = int(row["job_count"] or 0)
    return counts


def running_encode_job_query(*, include_progress: bool = True) -> Select:
    return (
        select(
            encode_jobs.c.job_id,
            encode_jobs.c.started_at,
            encode_jobs.c.prefix,
            encode_jobs.c.item_count,
            encode_jobs.c.bypass_schedule,
            encode_jobs.c.schedule_close_deadline_at,
            (encode_jobs.c.progress_json if include_progress else null()).label("progress_json"),
            _running_job_host_key_sql().label("host_key"),
        )
        .where(encode_jobs.c.status == "running")
        .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
        .order_by(encode_jobs.c.created_at.asc())
        .limit(32)
    )


def running_encode_jobs_for_hosts(
        connection: DBClient, *, format_eta_seconds: Any, include_progress: bool = True,
) -> list[dict[str, Any]]:
    rows = connection.execute(running_encode_job_query(include_progress=include_progress)).mappings().fetchall()
    jobs: list[dict[str, Any]] = []
    for row in rows:
        progress = _loads_progress_payload(row["progress_json"])
        decorated_progress = _decorate_running_job_progress(progress, format_eta_seconds=format_eta_seconds)
        jobs.append(
            {
                "job_id": str(row["job_id"]),
                "started_at": row["started_at"],
                "prefix": str(row["prefix"]),
                "item_count": int(row["item_count"] or 0),
                "bypass_schedule": bool(row["bypass_schedule"]),
                "schedule_close_deadline_at": row["schedule_close_deadline_at"],
                "host_key": str(row["host_key"] or "").strip(),
                "progress": decorated_progress,
            }
        )
    return jobs


def _running_job_host_key_sql() -> Any:
    def json_text_value(column: Any, key: str) -> Any:
        return func.nullif(func.trim(func.json_extract(column, key)), "")

    current_key = json_text_value(encode_jobs.c.host_json, "$.key")
    current_host = json_text_value(encode_jobs.c.host_json, "$.host")
    current_label = json_text_value(encode_jobs.c.host_json, "$.label")
    last_key = json_text_value(encode_jobs.c.last_host_json, "$.key")
    last_host = json_text_value(encode_jobs.c.last_host_json, "$.host")
    last_label = json_text_value(encode_jobs.c.last_host_json, "$.label")
    return func.coalesce(
        current_key,
        current_host,
        current_label,
        last_key,
        last_host,
        last_label,
    )


def _loads_progress_payload(raw_progress: Any) -> dict[str, Any]:
    if not raw_progress:
        return {}
    try:
        loaded = json.loads(str(raw_progress))
    except json.JSONDecodeError:
        return {}
    return object_dict(loaded)


def _decorate_running_job_progress(progress: dict[str, Any], *, format_eta_seconds: Any) -> dict[str, Any]:
    total_duration_seconds = float_value(progress.get("total_duration_seconds"))
    overall_completed_duration_seconds = float_value(progress.get("overall_completed_duration_seconds"))
    remaining_duration_seconds = _float_or_none(progress.get("remaining_duration_seconds"), allow_zero=True)
    if remaining_duration_seconds is None:
        remaining_duration_seconds = max(total_duration_seconds - overall_completed_duration_seconds, 0.0)
    percent_complete = _float_or_none(progress.get("percent_complete"), allow_zero=True)
    if percent_complete is None and total_duration_seconds > 0:
        percent_complete = min(overall_completed_duration_seconds / total_duration_seconds, 1.0) * 100.0
    # Zero is not an estimate: it is what a job reports before it has one.
    eta_seconds = _float_or_none(progress.get("eta_seconds"))
    speed = _float_or_none(progress.get("speed"))
    if eta_seconds is None and speed not in {None, 0.0} and remaining_duration_seconds > 0:
        eta_seconds = remaining_duration_seconds / speed
    if str(progress.get("progress_state") or "").strip().lower() in {"quality_search", "starting"}:
        # Compression has not started, so no reading says how long it will take.
        eta_seconds = None
    return {
        **progress,
        "total_duration_seconds": total_duration_seconds,
        "overall_completed_duration_seconds": overall_completed_duration_seconds,
        "remaining_duration_seconds": remaining_duration_seconds,
        "percent_complete": percent_complete,
        "eta_seconds": eta_seconds,
        "eta_copy": format_eta_seconds(eta_seconds),
    }


def _float_or_none(value: Any, *, allow_zero: bool = False) -> float | None:
    number = float_value(value)
    if allow_zero:
        if number < 0:
            return None
        return number
    if number <= 0:
        return None
    return number


def host_config_for_key(config: MediaforceConfig, host_key: str) -> dict[str, Any]:
    for host in config.remote_hosts:
        ssh_host = str(host.get("host") or "")
        label = str(host.get("label") or ssh_host or "remote")
        if host_key in {ssh_host, label}:
            return host
    return {}


def host_lifecycle_start_command(host: dict[str, Any] | None) -> str:
    return str(object_dict(host).get("start_command") or "").strip()


def host_lifecycle_stop_command(host: dict[str, Any] | None) -> str:
    return str(object_dict(host).get("stop_command") or "").strip()


def host_lifecycle_start_timeout_seconds(host: dict[str, Any] | None) -> int:
    try:
        return max(1, int(str(object_dict(host).get("start_timeout_seconds") or "180")))
    except (TypeError, ValueError):
        return 180


def fresh_host_status_for_key(config: MediaforceConfig, host_key: str) -> HostStatus | None:
    statuses = collect_host_statuses(config, [
        host for host in config.remote_hosts
        if isinstance(host, dict) and host_key in {str(host.get("host") or ""), str(host.get("label") or "")}
    ])
    for status in statuses:
        publish_host_status(config, status)
    return next((status for status in statuses if host_key in {status.key, status.label}), None)


def ensure_encode_host_ready(
        config: MediaforceConfig,
        host_payload: dict[str, Any] | None,
        *,
        lifecycle_command_timeout_seconds: int,
        lifecycle_poll_seconds: float,
) -> bool:
    host = object_dict(host_payload)
    host_key = str(host.get("key") or host.get("host") or host.get("label") or "").strip()
    if not host_key:
        return False
    status = fresh_host_status_for_key(config, host_key)
    if status is not None and not status.available:
        status = _recover_host_mounts(config, host, status)
    if status is not None and status.available:
        _confirm_full_wake(config, host, status)
        return False
    start_command = host_lifecycle_start_command(host)
    if not start_command:
        raise RuntimeError(unavailable_host_error_message(status))
    result = run_host_lifecycle_command(host, start_command, timeout=lifecycle_command_timeout_seconds)
    if result.returncode != 0:
        raise RuntimeError(lifecycle_command_error_detail(result, "host start command failed"))
    deadline = time.monotonic() + host_lifecycle_start_timeout_seconds(host)
    while time.monotonic() < deadline:
        refreshed = fresh_host_status_for_key(config, host_key)
        if refreshed is not None:
            refreshed = _recover_host_mounts(config, host, refreshed)
            if refreshed.available:
                _confirm_full_wake(config, host, refreshed)
                return True
        time.sleep(lifecycle_poll_seconds)
    refreshed = fresh_host_status_for_key(config, host_key)
    if refreshed is not None:
        refreshed = _recover_host_mounts(config, host, refreshed)
        if refreshed.available:
            _confirm_full_wake(config, host, refreshed)
            return True
    detail = refreshed.detail if refreshed is not None else None
    message = refreshed.message if refreshed is not None else f"Timed out waiting for {host_key}"
    raise RuntimeError(detail or message or f"Timed out waiting for {host_key}")


def ensure_sample_host_ready(config: MediaforceConfig, host_payload: dict[str, Any] | None) -> HostStatus:
    host = object_dict(host_payload)
    host_key = str(host.get("key") or host.get("host") or host.get("label") or "").strip()
    if not host_key:
        raise HostReadinessError("Sample host is not configured.", failure_kind="host_configuration")
    status = fresh_host_status_for_key(config, host_key)
    if status is None:
        raise HostReadinessError("Sample host is not available.", failure_kind="host_unavailable")
    status = _recover_host_mounts(config, host, status)
    if not status.available:
        raise HostReadinessError(
            status.detail or status.message or "Sample host is not available.",
            failure_kind=status.check_failure if status.check_failure in {"controller_storage_unavailable", "controller_media_access"} else "host_unavailable",
        )
    return _confirm_full_wake(config, host, status)


def _confirm_full_wake(config: MediaforceConfig, host: dict[str, Any], status: HostStatus) -> HostStatus:
    if not status.dark_wake:
        return status
    run_remote_command(
        host, ["sh", "-c", REQUEST_FULL_WAKE_SHELL_LINE], _FULL_WAKE_REQUEST_TIMEOUT_SECONDS, wake_before_connect=False,
    )
    refreshed = fresh_host_status_for_key(config, status.key)
    if refreshed is None or not refreshed.available or refreshed.dark_wake:
        raise HostReadinessError(
            f"{status.label} didn't wake up fully. Mediaforce will try again.", failure_kind="host_unavailable",
        )
    return refreshed


def _recover_host_mounts(
        config: MediaforceConfig,
        host: dict[str, Any],
        status: HostStatus,
) -> HostStatus:
    if not status.missing_mounts:
        return status
    if host_status_targets_current_machine(status):
        raise HostReadinessError(
            controller_storage_admission_issue(config, host)
            or "Controller storage is unavailable; automatic recovery will check it again.",
            failure_kind="controller_storage_unavailable",
        )
    # The background pass, which never opens a dialog: unattended work must not leave one that
    # nobody answers, because it keeps that computer out of work until someone does (#1344).
    connected, message = retry_host_connection(config, str(host.get("host") or ""), requested=False)
    if not connected:
        raise HostReadinessError(message, failure_kind="host_unavailable")
    host_key = str(host.get("key") or host.get("host") or host.get("label") or status.key).strip()
    return fresh_host_status_for_key(config, host_key) or status


def stop_encode_host_if_configured(host_payload: dict[str, Any] | None, *,
                                   lifecycle_command_timeout_seconds: int) -> None:
    host = object_dict(host_payload)
    stop_command = host_lifecycle_stop_command(host)
    if not stop_command:
        return
    result = run_host_lifecycle_command(host, stop_command, timeout=lifecycle_command_timeout_seconds)
    if result.returncode != 0:
        raise RuntimeError(lifecycle_command_error_detail(result, "host stop command failed"))


def default_sample_host_key(
        config: MediaforceConfig,
        *,
        safe_collect_statuses: Any,
        window_open: Callable[[HostStatus], bool] = lambda _status: True,
) -> str:
    statuses = [
        status
        for status in sample_calibration_host_statuses(config, safe_collect_statuses=safe_collect_statuses)
        if window_open(status)
    ]
    ready_key = default_sample_host_key_from_statuses(statuses)
    if ready_key:
        return ready_key
    for status in statuses:
        host = host_config_for_key(config, status.key)
        if remote_mount_recovery_supported(config, host, status):
            return status.key
    return ""


def default_sample_host_key_from_statuses(
        statuses: list[HostStatus],
        *,
        window_open: Callable[[HostStatus], bool] = lambda _status: True,
) -> str:
    open_statuses = [status for status in statuses if window_open(status)]
    for status in open_statuses:
        if status.available and host_status_targets_current_machine(status):
            return status.key
    for status in open_statuses:
        if status.available:
            return status.key
    return ""


def sample_calibration_host_statuses(config: MediaforceConfig, *, safe_collect_statuses: Any) -> list[HostStatus]:
    hosts: list[HostStatus] = []
    for status in safe_collect_statuses(config):
        capabilities = {capability.lower() for capability in status.capabilities}
        if "sample_calibration" in capabilities:
            hosts.append(status)
    return hosts


def sample_host_options(
        config: MediaforceConfig,
        *,
        safe_collect_statuses: Any,
        schedule_fields_for_host: Any | None = None,
) -> list[dict[str, Any]]:
    return sample_host_options_from_statuses(
        sample_calibration_host_statuses(config, safe_collect_statuses=safe_collect_statuses),
        schedule_fields_for_host=schedule_fields_for_host,
    )


def sample_host_options_from_statuses(
        statuses: list[HostStatus],
        *,
        schedule_fields_for_host: Any | None = None,
) -> list[dict[str, Any]]:
    options: list[dict[str, Any]] = []
    for status in statuses:
        schedule_fields = object_dict(schedule_fields_for_host(status)) if schedule_fields_for_host else {}
        storage_recovery_available = bool(schedule_fields.get("storage_recovery_available"))
        outside_window = schedule_fields.get("schedule_open") is False
        if outside_window:
            detail = SAMPLE_HOST_OUTSIDE_WINDOW_DETAIL
        elif storage_recovery_available:
            detail = "Storage will reconnect when the test starts."
        elif not status.available:
            detail = status.message
        else:
            detail = "This machine" if host_status_targets_current_machine(status) else "Remote host"
        options.append(
            {
                "key": status.key,
                "label": status.label,
                "detail": detail,
                "available": (status.available or storage_recovery_available) and not outside_window,
                **schedule_fields,
            }
        )
    return options
