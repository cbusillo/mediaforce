import json
import re
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, Collection, Mapping, NamedTuple, Sequence

from sqlalchemy import delete
from sqlalchemy import func
from sqlalchemy import literal_column
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from mediaforce.core.db import DBClient
from mediaforce.core.db import DBRow
from mediaforce.core.db_tables import encode_jobs
from mediaforce.core.db_tables import encode_queue_state, library_items
from mediaforce.core.type_defs import int_value, object_dict, object_list
from mediaforce.library.background_work import background_work_is_paused
from mediaforce.library.media_scopes import MediaScope, resolve_media_scope, scope_prefix_overlap_filter, scope_rel_path_filter
from mediaforce.library.motion_keep_state import kept_original_clause

DEFAULT_QUEUE_NAME = "heavy"
DEFAULT_SCHEDULER_POLICY = {
    "mode": "anytime",
    "start_hour": 22,
    "end_hour": 8,
    "timezone": "controller_local",
}
SEASON_DAY_PATTERN = re.compile(r"(\d{2})-(\d{2})")
LEAP_YEAR = 2000
DISPLAY_ENCODE_JOB_KINDS = ("single", "folder")
RUNNABLE_ENCODE_JOB_KINDS = ("single", "shard")
ACTIVE_ENCODE_JOB_STATUSES = ("queued", "retry_backoff", "running")
QUEUED_ENCODE_JOB_STATUSES = ("queued", "retry_backoff")
RECENT_ENCODE_JOB_STATUSES = ("completed", "failed", "stopped", "needs_attention")

_PERSISTED_ENCODE_HOST_KEYS = (
    "allowed_libraries",
    "capabilities",
    "failure_streak",
    "ffmpeg_path",
    "host",
    "key",
    "label",
    "media_access",
    "mode",
    "platform",
    "priority",
    "repo_path",
    "schedule_profile",
    "schedule_timezone",
    "scratch_root",
    "scratch_admission_started",
    "size_search_tools",
    "source_roots",
    "staging_root",
    "start_command",
    "start_timeout_seconds",
    "stop_command",
    "utc_offset_minutes",
    "videotoolbox_available",
)
_ENCODE_JOB_HOST_REPAIR_LENGTH_THRESHOLD = 65_536


def season_day(value: object) -> tuple[int, int] | None:
    match = SEASON_DAY_PATTERN.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    month, day = int(match.group(1)), int(match.group(2))
    try:
        date(LEAP_YEAR, month, day)
    except ValueError:
        return None
    return month, day


def season_covers(first: tuple[int, int], last: tuple[int, int], local_date: date) -> bool:
    month_day = (local_date.month, local_date.day)
    if first <= last:
        return first <= month_day <= last
    return month_day >= first or month_day <= last


def size_answer_keeps_original(analysis: Mapping[str, Any]) -> bool:
    return object_dict(analysis.get("owner_size_decision")).get("answer") == "keep_original"


def unfinished_breakdown_groups(progress: Any) -> list[dict[str, Any]]:
    """A folder's unfinished files grouped by reason, from its progress mapping or stored progress JSON."""
    if isinstance(progress, str):
        try:
            progress = json.loads(progress)
        except json.JSONDecodeError:
            return []
    return [
        group
        for group in (object_dict(value) for value in object_list(object_dict(progress).get("unfinished_breakdown")))
        if int_value(group.get("count")) > 0 and str(group.get("label") or "").strip()
    ]


def unfinished_breakdown_summary(groups: list[dict[str, Any]]) -> str:
    """Every unfinished reason with its file count, in the breakdown's order (the owner's first)."""
    return " · ".join(f"{int_value(group['count'])} {str(group['label']).strip()}" for group in groups)


def unfinished_items_summary(counts: Mapping[str, Any]) -> str | None:
    needs_attention = int_value(counts.get("left_out_needs_attention_item_count"))
    failed = int_value(counts.get("left_out_failed_item_count"))
    parts: list[str] = []
    if needs_attention:
        parts.append(f"{needs_attention} {'item' if needs_attention == 1 else 'items'} waiting for you")
    if failed:
        parts.append(f"{failed} that didn't finish")
    if not parts:
        return None
    return " and ".join(parts)



def ensure_queue_state(connection: DBClient, *, queue_name: str = DEFAULT_QUEUE_NAME, updated_at: str) -> None:
    statement = sqlite_insert(encode_queue_state).values(
        queue_name=queue_name,
        is_paused=0,
        stop_requested=0,
        active_job_id=None,
        updated_at=updated_at,
    )
    connection.execute(statement.on_conflict_do_nothing(index_elements=[encode_queue_state.c.queue_name]))


def load_queue_state(connection: DBClient, *, queue_name: str = DEFAULT_QUEUE_NAME) -> dict[str, Any]:
    row = connection.execute(
        select(
            encode_queue_state.c.queue_name,
            encode_queue_state.c.is_paused,
            encode_queue_state.c.stop_requested,
            encode_queue_state.c.active_job_id,
            encode_queue_state.c.updated_at,
        ).where(encode_queue_state.c.queue_name == queue_name)
    ).mappings().fetchone()
    if row is None:
        return {
            "queue_name": queue_name,
            "is_paused": False,
            "stop_requested": False,
            "active_job_id": None,
            "updated_at": None,
            "scheduler": dict(DEFAULT_SCHEDULER_POLICY),
        }
    return {
        "queue_name": str(row["queue_name"]),
        "is_paused": bool(row["is_paused"]),
        "stop_requested": bool(row["stop_requested"]),
        "active_job_id": row["active_job_id"],
        "updated_at": row["updated_at"],
        "scheduler": dict(DEFAULT_SCHEDULER_POLICY),
    }


def automatic_production_is_paused(connection: DBClient) -> bool:
    return bool(load_queue_state(connection)["is_paused"]) or background_work_is_paused(connection)


def save_queue_state(connection: DBClient, payload: dict[str, Any]) -> None:
    values = {
        "queue_name": payload["queue_name"],
        "is_paused": int(bool(payload.get("is_paused"))),
        "stop_requested": int(bool(payload.get("stop_requested"))),
        "active_job_id": payload.get("active_job_id"),
        "updated_at": payload["updated_at"],
    }
    statement = sqlite_insert(encode_queue_state).values(**values)
    connection.execute(
        statement.on_conflict_do_update(
            index_elements=[encode_queue_state.c.queue_name],
            set_={
                "is_paused": statement.excluded.is_paused,
                "stop_requested": statement.excluded.stop_requested,
                "active_job_id": statement.excluded.active_job_id,
                "updated_at": statement.excluded.updated_at,
            },
        )
    )


def save_encode_job(connection: DBClient, payload: dict[str, Any]) -> None:
    values = _serialize_encode_job(payload)
    statement = sqlite_insert(encode_jobs).values(**values)
    connection.execute(
        statement.on_conflict_do_update(
            index_elements=[encode_jobs.c.job_id],
            set_={column: getattr(statement.excluded, column) for column in values if column != "job_id"},
        )
    )


def stop_pending_scope_encodes(connection: DBClient, prefix: str, reason: str, now: str) -> None:
    connection.execute(update(encode_jobs).where(
        scope_rel_path_filter(encode_jobs.c.prefix, prefix),
        encode_jobs.c.status.in_(QUEUED_ENCODE_JOB_STATUSES)
        | ((encode_jobs.c.job_kind == "folder") & (encode_jobs.c.status == "running")),
    ).values(status="stopped", terminal_reason=reason, waiting_reason=None, finished_at=now, updated_at=now))


def remove_kept_encode_files(connection: DBClient, job: dict[str, Any], now: str) -> bool:
    files = _manifest_files(Path(job["manifest_path"]))
    indexes = encode_run_manifest_indexes(job, len(files))
    remaining = available_encode_indexes(connection, files, indexes)
    if remaining == indexes:
        return False
    if remaining:
        job.update(manifest_indexes=remaining, item_count=len(remaining), updated_at=now)
    else:
        job.update(status="stopped", terminal_reason="kept_original", error="You chose to keep this file original.",
                   waiting_reason=None, finished_at=now, updated_at=now)
    save_encode_job(connection, job)
    return not remaining


def available_encode_indexes(connection: DBClient, files: Sequence["EncodeRunFile"], indexes: list[int]) -> list[int]:
    ids = {files[index].library_item_id for index in indexes}
    paths = {files[index].rel_path for index in indexes if not files[index].library_item_id}
    kept = connection.execute(select(library_items.c.id, library_items.c.rel_path).where(
        library_items.c.id.in_(ids) | library_items.c.rel_path.in_(paths), kept_original_clause(library_items.c.id),
    )).all()
    if not kept:
        return indexes
    kept_ids = {row.id for row in kept}
    kept_paths = {row.rel_path for row in kept}
    return [index for index in indexes if files[index].library_item_id not in kept_ids and files[index].rel_path not in kept_paths]


def host_allows_library(host: Mapping[str, Any], library: str) -> bool:
    allowed = host.get("allowed_libraries")
    return not isinstance(allowed, list) or not allowed or library.casefold() in {str(value).strip().casefold() for value in allowed}


def untried_size_search_computer(computer: Mapping[str, Any], tried: Mapping[str, Any], library: str) -> bool:
    if ("encode_queue" not in (computer.get("capabilities") or []) or not host_allows_library(computer, library)
            or computer.get("schedule_open") is False and not computer.get("schedule_next_opens_at")):
        return False
    key = str(computer.get("key") or "")
    version = computer.get("size_search_tools")
    versions = tried.get("tools") or []
    return bool(key and version not in versions and (
        key not in tried.get("hosts", []) or version and key in tried.get("versioned_hosts", [])))


def persisted_encode_host_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    host_payload = payload if isinstance(payload, dict) else {}
    persisted: dict[str, Any] = {}
    for key in _PERSISTED_ENCODE_HOST_KEYS:
        value = host_payload.get(key)
        if key in {"allowed_libraries", "capabilities"}:
            if isinstance(value, list):
                persisted[key] = [str(item) for item in value if isinstance(item, str)]
            continue
        if key == "source_roots":
            if isinstance(value, dict):
                persisted[key] = {
                    str(root_key): str(root_value)
                    for root_key, root_value in value.items()
                    if isinstance(root_key, str) and root_value is not None
                }
            continue
        if key in {"priority", "start_timeout_seconds", "utc_offset_minutes"}:
            if value in {None, ""}:
                continue
            try:
                persisted[key] = int(value)
            except (TypeError, ValueError):
                continue
            continue
        if key == "failure_streak":
            if value in {None, ""}:
                continue
            try:
                persisted[key] = max(1, int(value))
            except (TypeError, ValueError):
                continue
            continue
        if key in {"videotoolbox_available", "scratch_admission_started"}:
            if value is None:
                continue
            persisted[key] = bool(value)
            continue
        if value is None:
            continue
        text = str(value).strip()
        if text:
            persisted[key] = text
    return persisted


def repair_persisted_encode_job_hosts(connection: DBClient) -> int:
    rows = connection.execute(
        select(encode_jobs.c.job_id, encode_jobs.c.host_json, encode_jobs.c.last_host_json)
    ).mappings().fetchall()
    repaired = 0
    for row in rows:
        job_id = str(row["job_id"])
        host_payload, host_payload_malformed = _loads_host_payload_for_repair(row["host_json"])
        last_host_payload, last_host_payload_malformed = _loads_host_payload_for_repair(row["last_host_json"])
        sanitized_host = persisted_encode_host_payload(host_payload)
        sanitized_last_host = persisted_encode_host_payload(last_host_payload)
        if not str(sanitized_host.get("key") or sanitized_host.get("host") or "").strip():
            sanitized_host = {
                **sanitized_last_host,
                **sanitized_host,
            }
        if (
            not host_payload_malformed
            and not last_host_payload_malformed
            and host_payload == sanitized_host
            and last_host_payload == sanitized_last_host
        ):
            continue
        connection.execute(
            update(encode_jobs)
            .where(encode_jobs.c.job_id == job_id)
            .values(
                host_json=json.dumps(sanitized_host, sort_keys=True),
                last_host_json=json.dumps(sanitized_last_host, sort_keys=True),
            )
        )
        repaired += 1
    return repaired


def load_encode_job(connection: DBClient, job_id: str) -> dict[str, Any] | None:
    row = connection.execute(_encode_job_select().where(encode_jobs.c.job_id == job_id)).mappings().fetchone()
    return _hydrate_job(row) if row is not None else None


def load_latest_encode_job(connection: DBClient, prefix: str) -> dict[str, Any] | None:
    scope = resolve_media_scope(connection, prefix)
    row = connection.execute(
        _encode_job_select()
        .where(_prefix_overlap_filter(scope))
        .where(encode_jobs.c.job_kind.in_(DISPLAY_ENCODE_JOB_KINDS))
        .order_by(encode_jobs.c.created_at.desc(), _rowid_column().desc())
        .limit(1)
    ).mappings().fetchone()
    return _hydrate_job(row) if row is not None else None


def list_encode_runs_for_prefix(connection: DBClient, prefix: str) -> list[dict[str, Any]]:
    """Every run touching the prefix, newest first, as the owner sees them (no queue parts)."""
    scope = resolve_media_scope(connection, prefix)
    rows = connection.execute(
        _encode_job_select()
        .where(_prefix_overlap_filter(scope))
        .where(encode_jobs.c.job_kind.in_(DISPLAY_ENCODE_JOB_KINDS))
        .order_by(encode_jobs.c.created_at.desc(), _rowid_column().desc())
    ).mappings().fetchall()
    return [_hydrate_job(row) for row in rows]


def load_active_encode_job_for_prefix(connection: DBClient, prefix: str) -> dict[str, Any] | None:
    scope = resolve_media_scope(connection, prefix)
    row = connection.execute(
        _encode_job_select()
        .where(_prefix_overlap_filter(scope))
        .where(encode_jobs.c.job_kind.in_(DISPLAY_ENCODE_JOB_KINDS))
        .where(encode_jobs.c.status.in_(ACTIVE_ENCODE_JOB_STATUSES))
        .order_by(encode_jobs.c.created_at.desc(), _rowid_column().desc())
        .limit(1)
    ).mappings().fetchone()
    return _hydrate_job(row) if row is not None else None


def load_active_encode_jobs_for_prefix(connection: DBClient, prefix: str) -> list[dict[str, Any]]:
    """Every active job touching the prefix, including folder shards whose parent is no longer active."""
    scope = resolve_media_scope(connection, prefix)
    rows = connection.execute(
        _encode_job_select()
        .where(_prefix_overlap_filter(scope))
        .where(encode_jobs.c.status.in_(ACTIVE_ENCODE_JOB_STATUSES))
        .order_by(encode_jobs.c.created_at.asc(), _rowid_column().asc())
    ).mappings().fetchall()
    return [_hydrate_job(row) for row in rows]


def _prefix_overlap_filter(scope: MediaScope) -> Any:
    return scope_prefix_overlap_filter(encode_jobs.c.prefix, scope)

def clear_terminal_encode_jobs_for_prefix(connection: DBClient, prefix: str, keep_job_ids: Collection[str] = ()) -> None:
    """Remove a prefix's ended jobs before it is planned again; never work that is queued or running."""
    connection.execute(
        delete(encode_jobs)
        .where(encode_jobs.c.prefix == prefix)
        .where(encode_jobs.c.job_id.not_in(list(keep_job_ids)))
        .where(encode_jobs.c.status.not_in(ACTIVE_ENCODE_JOB_STATUSES))
        .where(or_(encode_jobs.c.job_kind != "shard", encode_jobs.c.status != "completed"))
        .where(
            or_(
                encode_jobs.c.status.in_(RECENT_ENCODE_JOB_STATUSES),
                encode_jobs.c.job_kind == "shard",
            )
        )
    )


def list_terminal_encode_jobs_for_prefix(connection: DBClient, prefix: str) -> list[dict[str, Any]]:
    """Every ended run of exactly this prefix still on record, newest first."""
    rows = connection.execute(
        _encode_job_select()
        .where(encode_jobs.c.prefix == prefix)
        .where(encode_jobs.c.status.in_(RECENT_ENCODE_JOB_STATUSES))
        .where(encode_jobs.c.job_kind.in_(DISPLAY_ENCODE_JOB_KINDS))
        .order_by(encode_jobs.c.created_at.desc(), _rowid_column().desc())
    ).mappings().fetchall()
    return [_hydrate_job(row) for row in rows]


def load_latest_terminal_encode_job_for_prefix(connection: DBClient, prefix: str) -> dict[str, Any] | None:
    row = connection.execute(
        _encode_job_select()
        .where(encode_jobs.c.prefix == prefix)
        .where(encode_jobs.c.status.in_(RECENT_ENCODE_JOB_STATUSES))
        .where(encode_jobs.c.job_kind.in_(DISPLAY_ENCODE_JOB_KINDS))
        .order_by(encode_jobs.c.created_at.desc(), _rowid_column().desc())
        .limit(1)
    ).mappings().fetchone()
    return _hydrate_job(row) if row is not None else None


def queue_position(connection: DBClient, job_id: str) -> tuple[int, int] | None:
    row = connection.execute(
        select(encode_jobs.c.created_at, _rowid_column())
        .where(encode_jobs.c.job_id == job_id)
        .where(encode_jobs.c.job_kind.in_(DISPLAY_ENCODE_JOB_KINDS))
        .where(encode_jobs.c.status.in_(QUEUED_ENCODE_JOB_STATUSES))
    ).mappings().fetchone()
    if row is None:
        return None
    created_at = str(row["created_at"])
    rowid = int(row["rowid"])
    position = int(connection.execute(
        select(func.count())
        .select_from(encode_jobs)
        .where(encode_jobs.c.job_kind.in_(DISPLAY_ENCODE_JOB_KINDS))
        .where(encode_jobs.c.status.in_(QUEUED_ENCODE_JOB_STATUSES))
        .where((encode_jobs.c.created_at < created_at) | ((encode_jobs.c.created_at == created_at) & (_rowid_column() <= rowid)))
    ).scalar_one())
    total = int(connection.execute(
        select(func.count())
        .select_from(encode_jobs)
        .where(encode_jobs.c.job_kind.in_(DISPLAY_ENCODE_JOB_KINDS))
        .where(encode_jobs.c.status.in_(QUEUED_ENCODE_JOB_STATUSES))
    ).scalar_one())
    return position, total


def list_encode_jobs(
        connection: DBClient,
        *,
        statuses: tuple[str, ...],
        limit: int = 8,
        job_kinds: tuple[str, ...] | None = None,
        newest_first: bool = False,
) -> list[dict[str, Any]]:
    statement = _encode_job_select().where(encode_jobs.c.status.in_(statuses))
    if job_kinds is not None:
        statement = statement.where(encode_jobs.c.job_kind.in_(job_kinds))
    order_by = (
        (encode_jobs.c.created_at.desc(), _rowid_column().desc())
        if newest_first
        else (encode_jobs.c.created_at.asc(), _rowid_column().asc())
    )
    rows = connection.execute(
        statement.order_by(*order_by).limit(limit)
    ).mappings().fetchall()
    return [_hydrate_job(row) for row in rows]


def list_child_encode_jobs(connection: DBClient, parent_job_id: str) -> list[dict[str, Any]]:
    rows = connection.execute(
        _encode_job_select()
        .where(encode_jobs.c.parent_job_id == parent_job_id)
        .order_by(encode_jobs.c.created_at.asc(), _rowid_column().asc())
    ).mappings().fetchall()
    return [_hydrate_job(row) for row in rows]


def list_pending_encode_jobs(connection: DBClient, *, limit: int) -> list[dict[str, Any]]:
    """Complete runnable inventory with only scheduler-decoration inputs; never display rows."""
    rows = connection.execute(
        select(
            encode_jobs.c.status, encode_jobs.c.host_json, encode_jobs.c.bypass_schedule,
            encode_jobs.c.attempt_count, encode_jobs.c.waiting_reason, encode_jobs.c.progress_json,
            encode_jobs.c.started_at, encode_jobs.c.schedule_close_deadline_at,
        )
        .where(encode_jobs.c.status.in_(QUEUED_ENCODE_JOB_STATUSES))
        .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
        .order_by(encode_jobs.c.created_at.asc(), _rowid_column().asc())
        .limit(limit)
    ).mappings()
    return [
        {
            "status": str(row["status"]), "host": _loads_host_payload(row["host_json"]),
            "bypass_schedule": bool(row["bypass_schedule"]),
            "attempt_count": int(row["attempt_count"] or 0), "waiting_reason": row["waiting_reason"],
            "progress": json.loads(str(row["progress_json"])) if row["progress_json"] else None,
            "started_at": row["started_at"], "schedule_close_deadline_at": row["schedule_close_deadline_at"],
        }
        for row in rows
    ]


def summarize_encode_queue(
        connection: DBClient,
        *,
        library_types: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    queued = list_encode_jobs(connection, statuses=QUEUED_ENCODE_JOB_STATUSES, job_kinds=DISPLAY_ENCODE_JOB_KINDS)
    running = list_encode_jobs(connection, statuses=("running",), limit=2, job_kinds=DISPLAY_ENCODE_JOB_KINDS)
    recent = list_encode_jobs(
        connection,
        statuses=RECENT_ENCODE_JOB_STATUSES,
        limit=6,
        job_kinds=DISPLAY_ENCODE_JOB_KINDS,
        newest_first=True,
    )
    counts = {
        "queued": _count_jobs(connection, statuses=QUEUED_ENCODE_JOB_STATUSES, job_kinds=DISPLAY_ENCODE_JOB_KINDS),
        "running": count_running_encode_runs(connection),
        "retry_backoff": _count_jobs(connection, statuses=("retry_backoff",), job_kinds=DISPLAY_ENCODE_JOB_KINDS),
        "needs_attention": _count_jobs(connection, statuses=("needs_attention",), job_kinds=DISPLAY_ENCODE_JOB_KINDS),
        # Counted on the runnable parts: a show whose row reads needs_attention can still have
        # episodes queued for a later host window, and the display counts above miss them.
        "pending_work": count_pending_encode_work(connection),
    }
    needs_attention = list_encode_jobs(
        connection,
        statuses=("needs_attention",),
        limit=counts["needs_attention"],
        job_kinds=DISPLAY_ENCODE_JOB_KINDS,
        newest_first=True,
    )
    from mediaforce.library.workflow_state import encode_job_attention_counts

    attention_jobs = [*needs_attention, *(job for job in [*running, *queued]
                                        if "left_out_needs_attention_item_count" in object_dict(job.get("progress")))]
    attention_counts = (
        encode_job_attention_counts(connection, attention_jobs, library_types=library_types) if attention_jobs else {}
    )
    needs_attention = [job for job in needs_attention if sum(attention_counts.get(str(job["job_id"]), {"unknown": 1}).values()) > 0]
    for job in attention_jobs:
        if (current := attention_counts.get(str(job["job_id"]))) is not None:
            job["attention_counts"] = current
            job["attention_summary"] = unfinished_items_summary(current)
            if "left_out_needs_attention_item_count" in object_dict(job.get("progress")):
                job["progress"] = {**object_dict(job.get("progress")), **current}
    counts["needs_attention"] = len(needs_attention)
    for job in [*queued, *running, *recent, *needs_attention]:
        job["media_scope"] = resolve_media_scope(
            connection,
            str(job.get("prefix") or ""),
            library_types=library_types,
        ).to_payload()
    state = load_queue_state(connection)
    pending = list_pending_encode_jobs(connection, limit=counts["pending_work"])
    return {
        "state": state,
        "pending": pending,
        "queued": queued,
        "running": running,
        "recent": recent,
        "needs_attention": needs_attention,
        "queued_count": counts["queued"],
        "running_count": counts["running"],
        "retry_backoff_count": counts["retry_backoff"],
        "needs_attention_count": counts["needs_attention"],
        "pending_work_count": counts["pending_work"],
    }


def count_running_encode_runs(connection: DBClient) -> int:
    return _count_jobs(connection, statuses=("running",), job_kinds=DISPLAY_ENCODE_JOB_KINDS)


def count_pending_encode_work(connection: DBClient) -> int:
    return _count_jobs(connection, statuses=QUEUED_ENCODE_JOB_STATUSES, job_kinds=RUNNABLE_ENCODE_JOB_KINDS)


def _count_jobs(connection: DBClient, *, statuses: tuple[str, ...], job_kinds: tuple[str, ...] | None = None) -> int:
    statement = select(func.count()).select_from(encode_jobs).where(encode_jobs.c.status.in_(statuses))
    if job_kinds is not None:
        statement = statement.where(encode_jobs.c.job_kind.in_(job_kinds))
    return int(connection.execute(statement).scalar_one())


def _encode_job_select() -> Any:
    return select(*encode_jobs.c, _rowid_column())


def _rowid_column() -> Any:
    return literal_column("rowid").label("rowid")


def _serialize_encode_job(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": payload["job_id"],
        "prefix": payload["prefix"],
        "job_kind": str(payload.get("job_kind") or "single"),
        "parent_job_id": payload.get("parent_job_id"),
        "status": payload["status"],
        "manifest_path": payload["manifest_path"],
        "manifest_indexes_json": (
            json.dumps(payload.get("manifest_indexes") or [], separators=(",", ":"))
            if payload.get("manifest_indexes") is not None
            else None
        ),
        "item_count": int_value(payload.get("item_count")),
        "saved_profile_path": payload.get("saved_profile_path"),
        "host_json": json.dumps(persisted_encode_host_payload(payload.get("host")), sort_keys=True),
        "last_host_json": json.dumps(persisted_encode_host_payload(payload.get("last_host")), sort_keys=True),
        "notes": str(payload.get("notes") or ""),
        "process_pid": payload.get("process_pid"),
        "error": payload.get("error"),
        "bypass_schedule": int(bool(payload.get("bypass_schedule"))),
        "attempt_count": int_value(payload.get("attempt_count")),
        "leased_at": payload.get("leased_at"),
        "lease_expires_at": payload.get("lease_expires_at"),
        "heartbeat_at": payload.get("heartbeat_at"),
        "worker_id": payload.get("worker_id"),
        "schedule_close_deadline_at": payload.get("schedule_close_deadline_at"),
        "retry_not_before": payload.get("retry_not_before"),
        "waiting_reason": payload.get("waiting_reason"),
        "terminal_reason": payload.get("terminal_reason"),
        "last_failure_kind": payload.get("last_failure_kind"),
        "last_failure_at": payload.get("last_failure_at"),
        "host_cooldown_until": payload.get("host_cooldown_until"),
        "progress_json": json.dumps(payload.get("progress") or {}, sort_keys=True) if payload.get("progress") is not None else None,
        "created_at": payload["created_at"],
        "started_at": payload.get("started_at"),
        "finished_at": payload.get("finished_at"),
        "updated_at": payload["updated_at"],
    }


def _hydrate_job(row: DBRow) -> dict[str, Any]:
    return {
        "job_id": str(row["job_id"]),
        "prefix": str(row["prefix"]),
        "job_kind": str(row["job_kind"] or "single"),
        "parent_job_id": row["parent_job_id"],
        "status": str(row["status"]),
        "manifest_path": str(row["manifest_path"]),
        "manifest_indexes": json.loads(str(row["manifest_indexes_json"] or "[]")) if row["manifest_indexes_json"] else None,
        "item_count": int(row["item_count"] or 0),
        "saved_profile_path": row["saved_profile_path"],
        "host": _loads_host_payload(row["host_json"]),
        "last_host": _loads_host_payload(row["last_host_json"]),
        "notes": str(row["notes"] or ""),
        "process_pid": row["process_pid"],
        "error": row["error"],
        "bypass_schedule": bool(row["bypass_schedule"]),
        "attempt_count": int(row["attempt_count"] or 0),
        "leased_at": row["leased_at"],
        "lease_expires_at": row["lease_expires_at"],
        "heartbeat_at": row["heartbeat_at"],
        "worker_id": row["worker_id"],
        "schedule_close_deadline_at": row["schedule_close_deadline_at"],
        "retry_not_before": row["retry_not_before"],
        "waiting_reason": row["waiting_reason"],
        "terminal_reason": row["terminal_reason"],
        "last_failure_kind": row["last_failure_kind"],
        "last_failure_at": row["last_failure_at"],
        "host_cooldown_until": row["host_cooldown_until"],
        "progress": json.loads(str(row["progress_json"] or "{}")) if row["progress_json"] else None,
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "updated_at": row["updated_at"],
    }


def _loads_host_payload(raw_payload: Any) -> dict[str, Any]:
    payload, _ = _loads_host_payload_for_repair(raw_payload)
    return payload


def _loads_host_payload_for_repair(raw_payload: Any) -> tuple[dict[str, Any], bool]:
    if isinstance(raw_payload, str) and not raw_payload.strip():
        return {}, True
    try:
        payload = json.loads(str(raw_payload or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}, True
    if not isinstance(payload, dict):
        return {}, True
    return payload, False


class EncodeRunFile(NamedTuple):
    library_item_id: int
    rel_path: str


def encode_run_manifest_rel_paths(run: Mapping[str, Any], *, strict_indexes: bool = False) -> list[str]:
    """Every file a run encodes, from its manifest only; empty when the manifest cannot be read."""
    return [item.rel_path for item in encode_run_manifest_files(run, strict_indexes=strict_indexes) if item.rel_path]


def encode_run_manifest_files(run: Mapping[str, Any], *, strict_indexes: bool = False) -> list[EncodeRunFile]:
    files = _manifest_files(Path(str(run.get("manifest_path") or "")).expanduser())
    if not files:
        return []
    indexes = encode_run_manifest_indexes(run, len(files), strict_indexes=strict_indexes)
    chosen = [files[index] for index in indexes]
    if strict_indexes and any(not (item.library_item_id > 0 or item.rel_path) for item in chosen):
        return []
    return chosen


def encode_run_manifest_indexes(run: Mapping[str, Any], item_count: int, *, strict_indexes: bool = False) -> list[int]:
    indexes = run.get("manifest_indexes")
    if strict_indexes and (
        (not isinstance(indexes, list) and (run.get("job_kind") == "shard" or indexes is not None))
        or (isinstance(indexes, list) and (not indexes or any(
            not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < item_count for index in indexes
        )))
    ):
        return []
    if isinstance(indexes, list):
        chosen = [index for index in indexes if isinstance(index, int) and 0 <= index < item_count]
        if chosen:
            return chosen
    return list(range(item_count))


def encode_run_rel_paths(run: Mapping[str, Any]) -> list[str]:
    """The files a run encodes, from its manifest, or from its own progress when the manifest is gone."""
    manifest_rel_paths = encode_run_manifest_rel_paths(run)
    if manifest_rel_paths:
        return manifest_rel_paths
    progress = object_dict(run.get("progress"))
    rel_path = str(
        object_dict(progress.get("failure_analysis")).get("item_rel_path")
        or progress.get("current_item_rel_path")
        or ""
    ).strip()
    return [rel_path] if rel_path else []


def _manifest_files(path: Path) -> tuple[EncodeRunFile, ...]:
    try:
        stat = path.stat()
    except OSError:
        return ()
    return _read_manifest_files(str(path), stat.st_mtime_ns, stat.st_size)


# Keyed on the file's modification time and size, so a rewritten manifest is read again.
@lru_cache(maxsize=256)
def _read_manifest_files(path: str, _mtime_ns: int, _size: int) -> tuple[EncodeRunFile, ...]:
    try:
        payload = object_dict(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return ()
    return manifest_file_references(payload)


def manifest_file_references(payload: Mapping[str, Any]) -> tuple[EncodeRunFile, ...]:
    files: list[EncodeRunFile] = []
    for raw in object_list(payload.get("items")):
        item = object_dict(raw)
        item_id = item.get("library_item_id", 0)
        stable_id = item_id if isinstance(item_id, int) and not isinstance(item_id, bool) and item_id > 0 else 0
        files.append(EncodeRunFile(stable_id, str(item.get("rel_path") or "").strip()))
    return tuple(files)
