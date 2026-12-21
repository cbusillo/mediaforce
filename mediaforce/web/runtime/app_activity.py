from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient
from mediaforce.core.db_tables import encode_jobs
from mediaforce.core.type_defs import float_value
from mediaforce.encoding.plain_failure import plain_failure_summary
from mediaforce.encoding.duration_estimate import estimate_encode_job_duration, estimate_fits_before_schedule_close, load_encode_duration_samples
from mediaforce.encoding.encode_queue import EncodeRunFile, RUNNABLE_ENCODE_JOB_KINDS, encode_run_manifest_files, list_encode_jobs, load_queue_state
from mediaforce.library.background_work import background_work_is_paused
from mediaforce.library.media_scopes import catalog_media_names
from mediaforce.web.runtime.app_computers import host_deadlines, season_title
from mediaforce.web.runtime.app_window import season_identity
from mediaforce.web.runtime.encode_runtime import _encode_job_estimate_items, _host_allows_library



FORECAST_REFRESH_SECONDS = 30


def work_forecast(
        connection: DBClient, config: MediaforceConfig, computers: list[dict[str, Any]], *, observed_at: datetime,
        next_season: str | None, storage_admits_work: bool, running_files: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    file_name = catalog_media_names(connection, config.library_type_map)
    until = observed_at + timedelta(hours=24)
    deadlines = [deadline for computer in computers for deadline in host_deadlines(computer, observed_at)]
    rows = []
    slots: list[dict[str, Any]] = []
    slides_with_clock = False
    for computer in computers:
        windows = [window for window in computer["work_windows"] if (_date(window["ends_at"]) or observed_at) > observed_at]
        running = running_files.get(computer["key"], [])
        rows.append({"key": computer["key"], "windows": windows,
                     "finish_current_file": computer["finish_current_file"]})
        if not computer.get("available") or computer.get("controller_storage_issue") or computer.get("active_flag") == "cooldown":
            continue
        if "encode_queue" not in computer.get("capabilities", []):
            continue
        capacity = int(computer.get("max_parallel_encodes") or 1)
        for index in range(capacity):
            if len(running) <= index < int(computer.get("active_encode_count") or 0):
                continue
            active = running[index] if index < len(running) else None
            available = _date(active.get("finishes_at")) if active else observed_at
            if available is not None and (not active or available > observed_at):
                slots.append({"computer": computer, "windows": windows, "available": available})
    count = connection.execute(select(func.count()).select_from(encode_jobs)).scalar_one()
    jobs = list_encode_jobs(connection, statuses=("queued", "retry_backoff"), limit=count, job_kinds=RUNNABLE_ENCODE_JOB_KINDS)
    samples = load_encode_duration_samples(connection)
    manifest_items_cache: dict[Path, list[dict[str, Any]] | None] = {}
    paused = bool(load_queue_state(connection).get("is_paused")) or background_work_is_paused(connection)
    lined_up = []
    for job in jobs:
        files = encode_run_manifest_files(job, strict_indexes=True)
        entry = {"id": job["job_id"], **season_identity(job["prefix"]),
                 "title": _job_title(job, files, file_name),
                 "starts_at": None, "finishes_at": None, "computer_key": None, "computer_name": None,
                 "waiting_code": "work_window"}
        lined_up.append(entry)
        if paused:
            entry["waiting_code"] = "paused"
            continue
        if not storage_admits_work:
            entry["waiting_code"] = "storage"
            continue
        if job["status"] == "retry_backoff":
            entry["waiting_code"] = "retry_check"
            entry["waiting_detail"] = plain_failure_summary(waiting_reason=job.get("waiting_reason"))
            continue
        items = _encode_job_estimate_items(job, manifest_items_cache=manifest_items_cache, strict_indexes=True)
        choices = []
        for slot in slots:
            computer = slot["computer"]
            if slot["available"] is None or not _host_allows_library(computer, job["prefix"].split("/")[0].lower()):
                continue
            if not items or any(float_value(item.get("duration_seconds")) <= 0 for item in items):
                slot["available"] = None
                continue
            estimate = estimate_encode_job_duration(items, computer, samples)
            if not estimate.host_sample_size:
                slot["available"] = None
                continue
            for window in slot["windows"]:
                start = max(slot["available"], _date(window["starts_at"]) or observed_at)
                if start >= until:
                    deadlines.append(start - timedelta(hours=24) + timedelta(microseconds=1))
                    break
                close = _date(window["closes_at"])
                if close is not None and (last_start := close - timedelta(seconds=estimate.total_seconds)) > observed_at:
                    deadlines.append(last_start + timedelta(microseconds=1))
                finish = start + timedelta(seconds=estimate.total_seconds)
                if estimate_fits_before_schedule_close(estimate, {"schedule_closes_at": window["closes_at"]}, now=start):
                    choices.append((start, finish, slot))
                    break
        if choices:
            start, finish, slot = min(choices, key=lambda choice: choice[0])
            slides_with_clock |= start == observed_at
            slot["available"] = finish
            entry.update(starts_at=start.isoformat(), finishes_at=finish.isoformat(),
                         computer_key=slot["computer"]["key"], computer_name=slot["computer"].get("label"), waiting_code=None)
        else:
            entry["waiting_code"] = "unknown_start"
            entry["waiting_detail"] = plain_failure_summary(waiting_reason=job.get("waiting_reason"))
    if slides_with_clock or (jobs and running_files and not paused and storage_admits_work):
        deadlines.append(observed_at + timedelta(seconds=FORECAST_REFRESH_SECONDS))
    for running in running_files.values():
        for file in running:
            finish = _date(file.get("finishes_at"))
            if finish is not None and finish > observed_at:
                deadlines.append(finish)
    return {"valid_until": min(deadlines).isoformat() if deadlines else None, "starts_at": observed_at.isoformat(), "ends_at": until.isoformat(), "computers": rows,
            "lined_up": sorted(lined_up, key=lambda file: file["starts_at"] or "9999"), "next_season": season_identity(next_season) if next_season else None}


def _job_title(job: Mapping[str, Any], files: list[EncodeRunFile], file_name: Callable[[str], str]) -> str:
    if len(files) == 1:
        return file_name(files[0].rel_path)
    count = len(files) or int(job.get("item_count") or 0)
    title = season_title(str(job["prefix"]), file_name)
    return f"{title}, {count} files" if count > 1 else title


def _date(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
