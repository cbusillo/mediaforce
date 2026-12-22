from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Any

from sqlalchemy import select

from mediaforce.core.media_storage import probe_media_path
from mediaforce.core.db import DBClient
from mediaforce.core.db_tables import item_events, library_items, staged_artifacts
FolderGroup = tuple[str, str, str, str]
ORIGINALS_REMOVED_EVENT = "originals_removed_confirmed"


@dataclass(slots=True)
class CompletedFolder:
    prefix: str
    title: str
    subtitle: str
    scope_label: str
    archived_backup_count: int
    archived_backup_size_bytes: int
    total_bytes_saved: int
    latest_promoted_at: str | None


def list_completed_folders(
        connection: DBClient,
        *,
        folder_group: Callable[[str], FolderGroup | None],
        archive_root: Path | None = None,
) -> list[CompletedFolder]:
    rows = connection.execute(
        select(
            library_items.c.rel_path,
            staged_artifacts.c.bytes_saved,
            staged_artifacts.c.library_item_id,
            staged_artifacts.c.promoted_at,
            staged_artifacts.c.archived_source_path,
        )
        .select_from(
            staged_artifacts.join(
                library_items,
                staged_artifacts.c.library_item_id == library_items.c.id,
            )
        )
        .where(staged_artifacts.c.promoted_at.is_not(None))
        .order_by(staged_artifacts.c.promoted_at.desc())
    ).mappings().fetchall()

    grouped: dict[str, CompletedFolder] = {}
    resolved_archive_root = archive_root.resolve() if archive_root is not None else None
    counted_backup_paths: set[Path] = set()
    item_folder_prefixes: dict[int, str] = {}
    for row in rows:
        rel_path = str(row["rel_path"] or "")
        group = folder_group(rel_path)
        if group is None:
            continue
        prefix, title, subtitle, scope_label = group
        item_folder_prefixes[int(row["library_item_id"])] = prefix
        folder = grouped.get(prefix)
        if folder is None:
            folder = CompletedFolder(
                prefix=prefix,
                title=title,
                subtitle=subtitle,
                scope_label=scope_label,
                archived_backup_count=0,
                archived_backup_size_bytes=0,
                total_bytes_saved=0,
                latest_promoted_at=None,
            )
            grouped[prefix] = folder
        folder.total_bytes_saved += int(row["bytes_saved"] or 0)
        promoted_at = _clean_text(row["promoted_at"])
        if promoted_at and (folder.latest_promoted_at is None or promoted_at > folder.latest_promoted_at):
            folder.latest_promoted_at = promoted_at
        archived_source_path = _clean_text(row["archived_source_path"])
        if not archived_source_path:
            continue
        archived_path = Path(archived_source_path)
        if resolved_archive_root is None or not _path_is_within_root(archived_path, resolved_archive_root):
            continue
        probe = probe_media_path(archived_path)
        if not probe.is_file or probe.info is None:
            continue
        folder.archived_backup_count += 1
        counted_backup_paths.add(archived_path.resolve())
        folder.archived_backup_size_bytes += probe.info.st_size

    # A later publish retains the previous rollback beside the latest original.
    # Include those retained copies in the same folder's owner-approved cleanup count.
    if archive_root is not None and resolved_archive_root is not None:
        retained_events = connection.execute(
            select(item_events.c.library_item_id, item_events.c.details_json).where(
                item_events.c.event_type.in_(("promotion_completed", "promotion_rollback_retained"))
            )
        ).mappings()
        for event in retained_events:
            retained_path = _clean_text(
                _event_details(event["details_json"]).get("retained_archive_backup_path")
            )
            if not retained_path:
                continue
            backup = Path(retained_path)
            if not _path_is_within_root(backup, resolved_archive_root) or backup.resolve() in counted_backup_paths:
                continue
            folder = grouped.get(item_folder_prefixes.get(int(event["library_item_id"]), ""))
            if folder is None:
                continue
            probe = probe_media_path(backup)
            if probe.is_file and probe.info is not None:
                folder.archived_backup_count += 1
                folder.archived_backup_size_bytes += probe.info.st_size
                counted_backup_paths.add(backup.resolve())

    return sorted(
        grouped.values(),
        key=lambda completed_folder: (
            completed_folder.archived_backup_count > 0,
            completed_folder.latest_promoted_at or "",
            completed_folder.total_bytes_saved,
            completed_folder.title,
        ),
        reverse=True,
    )


def record_deleted_original_backups(
        connection: DBClient,
        removed_paths: list[Path],
        *,
        folder_group: Callable[[str], FolderGroup | None],
) -> int:
    """Record originals Mediaforce itself deleted, so the operator is not asked to confirm them again."""
    removed = {str(path) for path in removed_paths}
    if not removed:
        return 0
    confirmed_item_ids = confirmed_originals_removed_item_ids(connection)
    rows = connection.execute(
        select(
            library_items.c.id,
            library_items.c.rel_path,
            staged_artifacts.c.archived_source_path,
        )
        .select_from(
            staged_artifacts.join(
                library_items,
                staged_artifacts.c.library_item_id == library_items.c.id,
            )
        )
        .where(staged_artifacts.c.promoted_at.is_not(None))
    ).mappings().fetchall()
    now = datetime.now(UTC).isoformat(timespec="seconds")
    recorded_count = 0
    for row in rows:
        archived_source_path = _clean_text(row["archived_source_path"])
        library_item_id = int(row["id"])
        if archived_source_path not in removed or library_item_id in confirmed_item_ids:
            continue
        group = folder_group(str(row["rel_path"] or ""))
        connection.execute(
            item_events.insert().values(
                library_item_id=library_item_id,
                created_at=now,
                event_type=ORIGINALS_REMOVED_EVENT,
                details_json=json.dumps(
                    {
                        "prefix": group[0] if group is not None else None,
                        "archived_source_path": archived_source_path,
                        "note": "Mediaforce deleted this original backup from the Cleanup folder.",
                    }
                ),
            )
        )
        recorded_count += 1
    if recorded_count > 0:
        connection.commit()
    return recorded_count


def confirmed_originals_removed_item_ids(connection: DBClient) -> set[int]:
    return {
        int(item_id)
        for item_id in connection.execute(
            select(item_events.c.library_item_id).where(
                item_events.c.event_type == ORIGINALS_REMOVED_EVENT
            )
        ).scalars()
    }


def _event_details(raw_details: object) -> dict[str, Any]:
    if isinstance(raw_details, dict):
        return raw_details
    if not isinstance(raw_details, str) or not raw_details.strip():
        return {}
    try:
        parsed = json.loads(raw_details)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return f"{value}".strip()


def _path_is_within_root(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root)
    except OSError:
        return False
