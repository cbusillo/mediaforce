"""The owner's answer to one file whose quality floor needs more than its size goal allows.

A yes records the same item-local size exception the automatic retry would, with the owner's
approval as added evidence, and queues only that file again. A no keeps the original and leaves
the file listed. Nothing else in its folder waits on the answer.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mediaforce.core.db import DBClient
from mediaforce.core.db_tables import item_events
from mediaforce.core.type_defs import int_value, object_dict, object_list
from mediaforce.encoding.encode_queue import load_encode_job, save_encode_job
from mediaforce.web.runtime.encode_runtime import apply_quality_floor_size_exception, restore_manifest_item, \
    larger_search_goal, size_exception_question
from mediaforce.web.runtime.file_encode_outcomes import current_size_search_file, stopped_search_item
from mediaforce.tuning.stream_budget import item_output_size_goal
from mediaforce.tuning.target_size_search import NO_QUALITY_SAFE_CANDIDATE
from mediaforce.web.runtime.folder_actions import active_encode_library_item_ids

SyncParentFn = Callable[[DBClient, dict[str, Any]], Any]

NOT_WAITING_MESSAGE = "This file is no longer waiting for a size decision."


def decide_size_exception(
        connection: DBClient,
        job_id: str,
        *,
        allow: bool,
        now_iso: Callable[[], str],
        sync_parent: SyncParentFn,
        larger_goal_bytes: int | None = None,
) -> dict[str, Any]:
    connection.exec_driver_sql("BEGIN IMMEDIATE")
    restore: list[Callable[[], None]] = []
    try:
        result = _decide(
            connection, job_id, allow=allow, now_iso=now_iso, sync_parent=sync_parent, on_rollback=restore.append,
                larger_goal_bytes=larger_goal_bytes,
        )
        if result["ok"]:
            connection.commit()
            return result
    except Exception:
        # The answer was not recorded, so the file's manifest item must not keep the exception either.
        # Put it back while this transaction still holds the write lock, so a later answer for the same
        # file cannot land in between and be undone.
        try:
            for undo in restore:
                undo()
        finally:
            connection.rollback()
        raise
    connection.rollback()
    return result


def _decide(
        connection: DBClient,
        job_id: str,
        *,
        allow: bool,
        now_iso: Callable[[], str],
        sync_parent: SyncParentFn,
        on_rollback: Callable[[Callable[[], None]], None],
        larger_goal_bytes: int | None,
) -> dict[str, Any]:
    child = load_encode_job(connection, str(job_id or "").strip())
    if child is None:
        return {"ok": False, "message": NOT_WAITING_MESSAGE}
    progress = dict(object_dict(child.get("progress")))
    analysis = dict(object_dict(progress.get("failure_analysis")))
    manifest_path = Path(str(child.get("manifest_path") or ""))
    index = int_value(analysis.get("manifest_index"))
    question = size_exception_question(child)
    if question is not None:
        if larger_goal_bytes is not None:
            return {"ok": False, "message": NOT_WAITING_MESSAGE}
        original_item = _manifest_item(manifest_path, index)
        library_item_id = int_value(original_item.get("library_item_id"))
        rel_path = question["rel_path"]
        sizes = {key: question[key] for key in ("goal_bytes", "smallest_quality_safe_bytes")}
    elif (file := current_size_search_file(connection, child)) is not None:
        index, original_item = stopped_search_item(child, file)
        library_item_id, rel_path = file
        analysis["item_rel_path"] = rel_path
        sizes = {}
        if allow:
            proposed = larger_search_goal(original_item)
            if proposed is None or larger_goal_bytes != proposed:
                return {"ok": False, "message": NOT_WAITING_MESSAGE}
            sizes = {"goal_bytes": int_value(item_output_size_goal(original_item).get("target_size_bytes")),
                     "proposed_target_size_bytes": proposed}
            analysis.update(manifest_index=index, target_size_bytes=sizes["goal_bytes"], reason=NO_QUALITY_SAFE_CANDIDATE,
                            proposed_target_size_bytes=proposed)
    else:
        return {"ok": False, "message": NOT_WAITING_MESSAGE}
    name = Path(rel_path).name
    if allow:
        # The file's own folder run is still active while its siblings encode; only its active parts count.
        active_item_ids = active_encode_library_item_ids(
            connection,
            str(child.get("prefix") or ""),
            exclude_job_ids={str(child.get("parent_job_id") or "")} - {""},
        )
        if active_item_ids is None or library_item_id in active_item_ids:
            return {
                "ok": False,
                "message": f"{name} is already queued again, so this answer would make it twice.",
            }
    if question and current_size_search_file(connection, child) != (library_item_id, rel_path):
        return {"ok": False, "message": NOT_WAITING_MESSAGE}
    if allow:
        if not original_item:
            return {"ok": False, "message": NOT_WAITING_MESSAGE}
        on_rollback(lambda: restore_manifest_item(manifest_path, index, original_item))
        if not apply_quality_floor_size_exception(child, analysis, owner_approved=True):
            return {
                "ok": False,
                "message": (
                    f"Mediaforce could not record the larger size for {name}. "
                    "Confirm this show's size choice, then answer again."
                ),
            }
    now = now_iso()
    decision = {
        "answer": "allow" if allow else "keep_original",
        "recorded_at": now,
        **sizes,
    }
    analysis["owner_size_decision"] = decision
    progress["failure_analysis"] = analysis
    child["progress"] = progress
    child["updated_at"] = now
    if allow:
        child.update(
            {
                "status": "queued",
                "host": {},
                "process_pid": None,
                "leased_at": None,
                "lease_expires_at": None,
                "heartbeat_at": None,
                "worker_id": None,
                "schedule_close_deadline_at": None,
                "retry_not_before": None,
                "waiting_reason": None,
                "terminal_reason": None,
                "finished_at": None,
            }
        )
    save_encode_job(connection, child)
    if library_item_id > 0:
        connection.execute(
            item_events.insert().values(
                library_item_id=library_item_id,
                created_at=now,
                event_type="owner_size_decision",
                details_json=json.dumps({**decision, "job_id": child["job_id"]}, sort_keys=True),
            )
        )
    sync_parent(connection, child)
    return {
        "ok": True,
        "action": "size_exception_allowed" if allow else "size_exception_declined",
        "job_id": child["job_id"],
        "rel_path": rel_path,
        "message": (
            f"{name} will be made again at the larger size."
            if allow
            else f"{name} keeps its original file."
        ),
    }


def _manifest_item(manifest_path: Path, index: int) -> dict[str, Any]:
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    items = object_list(object_dict(manifest).get("items"))
    if not 0 <= index < len(items):
        return {}
    return object_dict(items[index])
