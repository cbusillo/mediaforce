from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import func, select, update

from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient, DBRow
from mediaforce.core.db_tables import library_items, source_transitions, source_versions, staged_artifacts
from mediaforce.core.media_storage import MediaPathProbe, probe_media_path
from mediaforce.core.type_defs import object_dict
from mediaforce.core.utils import timestamp
from mediaforce.library.media_scopes import (
    MediaScope,
    resolve_media_scope,
    scope_rel_path_filter,
)
from mediaforce.library.remake_intents import remake_intent
from mediaforce.library.source_evidence import observe_file
from mediaforce.library.staged_validation import (
    awaits_check_after_final_size_miss,
    held_size_prediction,
    staged_validation_passed,
)

IntegrityDisposition = Literal[
    "promotable",
    "tracked",
    "unvalidated",
    "validation_failed",
    "size_held",
    "missing",
    "drifted",
    "orphaned",
    "partial_or_temporary",
    "remote_only_or_unreachable",
    "not_started",
    "retained",
]

MAX_INTEGRITY_RECORDS = 500
MAX_DISCOVERY_ENTRIES = 500
MAX_DETAIL_PAGE_SIZE = 100

_BLOCKING_DISPOSITION_VALUES: tuple[IntegrityDisposition, ...] = (
    "unvalidated",
    "validation_failed",
    "size_held",
    "missing",
    "drifted",
    "orphaned",
    "partial_or_temporary",
    "remote_only_or_unreachable",
    "not_started",
)
_BLOCKING_DISPOSITIONS: frozenset[IntegrityDisposition] = frozenset(_BLOCKING_DISPOSITION_VALUES)
_TEMPORARY_SUFFIXES = (".part", ".partial", ".tmp", ".temp", ".working")
_TEMPORARY_MARKERS = (".partial.", ".part.", ".tmp.", ".temp.", ".working.")
_IGNORED_DISCOVERY_NAMES = frozenset({".ds_store"})
# Incident recovery parks an untracked output beside the staging names as a hidden
# ".retained-<job>-<date>" file. It can never be promoted or overwritten by an encode, so it
# is reported without blocking the season's own outputs.
_RETAINED_OUTPUT_PREFIX = ".retained-"


@dataclass(frozen=True, slots=True)
class StagedIntegrityRecord:
    disposition: IntegrityDisposition
    item_id: int | None
    rel_path: str | None
    staging_path: str | None
    code: str
    next_action: str
    detail: str
    # The finished and predicted sizes of a file held for being far smaller than its sample predicted.
    size_prediction: dict[str, Any] | None = None
    publish_wait_reason: str | None = None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "disposition": self.disposition,
            "item_id": self.item_id,
            "rel_path": self.rel_path,
            "staging_path": self.staging_path,
            "code": self.code,
            "next_action": self.next_action,
            "detail": self.detail,
        }
        if self.size_prediction is not None:
            payload["size_prediction"] = self.size_prediction
        if self.publish_wait_reason is not None:
            payload["publish_wait_reason"] = self.publish_wait_reason
        return payload


@dataclass(frozen=True, slots=True)
class StagedIntegrityReport:
    scope: MediaScope
    records: tuple[StagedIntegrityRecord, ...]
    counts: dict[str, int]
    database_truncated: bool
    discovery_requested: bool
    discovery_truncated: bool
    discovery_entries_scanned: int

    @property
    def blocker_count(self) -> int:
        return sum(self.counts.get(disposition, 0) for disposition in _BLOCKING_DISPOSITIONS)

    def summary_payload(self) -> dict[str, Any]:
        blockers = [
            {
                "code": _disposition_code(disposition),
                "count": self.counts[disposition],
                "next_action": _next_action(disposition),
            }
            for disposition in sorted(_BLOCKING_DISPOSITIONS)
            if self.counts.get(disposition, 0)
        ]
        return {
            "scope": self.scope.to_payload(),
            "counts": dict(sorted(self.counts.items())),
            "blocker_count": self.blocker_count,
            "blockers": blockers,
            "database_truncated": self.database_truncated,
            "discovery": {
                "requested": self.discovery_requested,
                "truncated": self.discovery_truncated,
                "entries_scanned": self.discovery_entries_scanned,
            },
        }

    def detail_payload(self, *, offset: int, limit: int) -> dict[str, Any]:
        normalized_offset = max(0, offset)
        normalized_limit = min(max(1, limit), MAX_DETAIL_PAGE_SIZE)
        page = self.records[normalized_offset:normalized_offset + normalized_limit]
        return {
            **self.summary_payload(),
            "offset": normalized_offset,
            "limit": normalized_limit,
            "records": [record.to_payload() for record in page],
            "next_offset": (
                normalized_offset + len(page)
                if normalized_offset + len(page) < len(self.records)
                else None
            ),
        }


def staged_integrity_report(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str,
        *,
        discover: bool,
        record_limit: int = MAX_INTEGRITY_RECORDS,
        include_publish_reason: bool = True,
) -> StagedIntegrityReport:
    scope = resolve_media_scope(connection, prefix, library_types=config.library_type_map)
    return staged_integrity_report_for_scope(
        connection,
        config,
        scope,
        discover=discover,
        record_limit=record_limit,
        include_publish_reason=include_publish_reason,
    )


def staged_integrity_report_for_scope(
        connection: DBClient,
        config: MediaforceConfig,
        scope: MediaScope,
        *,
        discover: bool,
        record_limit: int = MAX_INTEGRITY_RECORDS,
        include_publish_reason: bool = True,
        probe_path: Callable[[Path], MediaPathProbe] = probe_media_path,
) -> StagedIntegrityReport:
    bounded_limit = min(max(1, record_limit), MAX_INTEGRITY_RECORDS)
    rows = _load_scope_rows(connection, scope, limit=bounded_limit + 1)
    database_truncated = len(rows) > bounded_limit
    rows = rows[:bounded_limit]
    staging_roots = _configured_staging_roots(config)
    records = []
    for row in rows:
        record = _classify_row(row, staging_roots, probe_path)
        delivery = object_dict(_parsed_validation(row["validation_json"]).get("automatic_publish"))
        if include_publish_reason and delivery.get("reason") and record.disposition != "tracked":
            reason = str(delivery["reason"])
            record = replace(record, publish_wait_reason=reason,
                             detail=record.detail if reason in record.detail else f"{record.detail} {reason}")
        records.append(record)
    discovery_truncated = bool(discover and database_truncated)
    entries_scanned = 0
    if discover and not database_truncated:
        discovered_records, discovery_truncated, entries_scanned = _discover_untracked_outputs(
            scope,
            staging_roots,
            output_suffix=f".{str(config.media.get('output_container') or 'mkv').lstrip('.')}",
            tracked_paths={_normalized_path(record.staging_path) for record in records if record.staging_path},
        )
        records.extend(discovered_records)
    records.sort(key=_record_sort_key)
    counts = Counter(record.disposition for record in records)
    return StagedIntegrityReport(
        scope=scope,
        records=tuple(records),
        counts=dict(counts),
        database_truncated=database_truncated,
        discovery_requested=discover,
        discovery_truncated=discovery_truncated,
        discovery_entries_scanned=entries_scanned,
    )


def integrity_disposition_blocks_promotion(disposition: IntegrityDisposition) -> bool:
    return disposition in _BLOCKING_DISPOSITIONS


def stage_stat_matches(stage: DBRow, info: os.stat_result) -> bool:
    size = _optional_int(stage["staging_size_bytes"])
    mtime = _optional_int(stage["staging_mtime_ns"])
    return (size is None or info.st_size == size) and (mtime is None or info.st_mtime_ns == mtime)


def reconcile_staged_copy(connection: DBClient, stage: DBRow) -> bool:
    path = Path(stage["staging_path"])
    size = path.stat().st_size
    validation = _parsed_validation(stage["validation_json"])
    pending_repair = object_dict(validation.get("prepared_container_repair"))
    repair = object_dict(validation.get("container_metadata_repair"))
    repaired_digest = pending_repair.get("sha256") if size == pending_repair.get("size_bytes") else None
    saved_digest = None
    if size == stage["staging_size_bytes"]:
        saved_digest = repair.get("sha256") if repair.get("repaired") is True else None
        if not saved_digest:
            saved_digest = _generated_output_digest(connection, stage, path)
    if not (saved_digest or repaired_digest):
        return False
    observed = observe_file(path, full_digest=True)
    if observed["size_bytes"] != size:
        return False
    values: dict[str, Any] = {"staging_mtime_ns": observed["stat"][3], "updated_at": timestamp()}
    if repaired_digest and observed["sha256"] == repaired_digest:
        validation.pop("prepared_container_repair")
        validation.pop("passed", None)
        validation["container_metadata_repair"] = {**pending_repair, "repaired": True}
        values.update(staging_size_bytes=size, validated_at=None, validation_json=json.dumps(validation))
    elif observed["sha256"] != saved_digest:
        return False
    result = connection.execute(
        update(staged_artifacts)
        .where(
            staged_artifacts.c.library_item_id == stage["library_item_id"],
            staged_artifacts.c.manifest_run_id == stage["manifest_run_id"],
            staged_artifacts.c.encode_completed_at == stage["encode_completed_at"],
            staged_artifacts.c.staging_path == stage["staging_path"],
            staged_artifacts.c.staging_size_bytes == stage["staging_size_bytes"],
            staged_artifacts.c.staging_mtime_ns == stage["staging_mtime_ns"],
            staged_artifacts.c.validation_json == stage["validation_json"],
            staged_artifacts.c.promoted_at.is_(None),
        )
        .values(**values)
    )
    if result.rowcount != 1:
        raise RuntimeError("The saved copy changed during checking")
    return True


def _generated_output_digest(connection: DBClient, stage: DBRow, path: Path) -> str | None:
    evidence = source_transitions.c.evidence_json
    digests = list(connection.execute(
        select(source_versions.c.sha256).distinct()
        .join(source_transitions, source_transitions.c.after_version_id == source_versions.c.version_id)
        .where(
            source_transitions.c.library_item_id == stage["library_item_id"],
            source_transitions.c.kind == "encode",
            source_transitions.c.outcome == "committed",
            source_transitions.c.recorded_at == stage["encode_completed_at"],
            func.json_extract(evidence, "$.manifest_run_id") == stage["manifest_run_id"],
            func.json_extract(evidence, "$.item_index") == stage["item_index"],
            func.json_extract(evidence, "$.encode_job_id") == stage["encode_job_id"],
            source_versions.c.role == "output",
            source_versions.c.size_bytes == stage["staging_size_bytes"],
            func.json_extract(source_versions.c.identity_json, "$.path") == str(path),
        )
    ).scalars())
    return digests[0] if len(digests) == 1 else None


def _load_scope_rows(connection: DBClient, scope: MediaScope, *, limit: int) -> list[DBRow]:
    query = (
        select(
            library_items.c.id.label("item_id"),
            library_items.c.source_path,
            library_items.c.rel_path,
            library_items.c.status,
            staged_artifacts.c.library_item_id.label("staged_library_item_id"),
            staged_artifacts.c.staging_path,
            staged_artifacts.c.staging_size_bytes,
            staged_artifacts.c.staging_mtime_ns,
            staged_artifacts.c.validation_json,
            staged_artifacts.c.validated_at,
            staged_artifacts.c.promoted_at,
            staged_artifacts.c.promoted_path,
            staged_artifacts.c.encode_host_key,
            staged_artifacts.c.encode_host_label,
            staged_artifacts.c.encode_media_access,
        )
        .select_from(
            library_items.outerjoin(
                staged_artifacts,
                staged_artifacts.c.library_item_id == library_items.c.id,
            )
        )
        .where(scope_rel_path_filter(library_items.c.rel_path, scope))
        .order_by(library_items.c.rel_path.asc())
        .limit(limit)
    )
    return list(connection.execute(query).mappings().fetchall())


def _parsed_validation(raw: Any) -> dict[str, Any]:
    try:
        return object_dict(json.loads(str(raw or "{}")))
    except (ValueError, TypeError):
        return {}


def _classify_row(
    row: DBRow, staging_roots: tuple[_StagingRoot, ...], probe_path: Callable[[Path], MediaPathProbe],
) -> StagedIntegrityRecord:
    item_id = int(row["item_id"])
    rel_path = str(row["rel_path"])
    status = str(row["status"] or "")
    staging_path = str(row["staging_path"] or "").strip() or None
    if status == "promoted" or row["promoted_at"] is not None:
        return _record("tracked", item_id, rel_path, staging_path, "Already replaced.")
    if remake_intent(row).get("state") == "removed":
        return _record("not_started", item_id, rel_path, staging_path,
                       "Finished copy removed; saved request not queued yet. Use Make again to retry.")
    if staging_path is None:
        disposition: IntegrityDisposition = (
            "not_started"
            if status in {"discovered", "planned", "approved"}
            else "missing"
        )
        detail = "Not compressed yet."
        return _record(disposition, item_id, rel_path, None, detail)
    path = Path(staging_path).expanduser()
    root = _staging_root_for_path(path, staging_roots)
    if _is_temporary_path(path):
        return _record(
            "partial_or_temporary",
            item_id,
            rel_path,
            staging_path,
            "The recorded staged path is a partial or temporary artifact.",
        )
    if root is None:
        return _record(
            "remote_only_or_unreachable",
            item_id,
            rel_path,
            staging_path,
            "The staged path is outside configured staging roots and cannot be inspected safely.",
        )
    probe = probe_path(path)
    stat_result = probe.info
    if stat_result is None:
        root_probe = probe_path(root.path)
        problem = probe.problem or root_probe.problem
        if problem is not None:
            return _record("remote_only_or_unreachable", item_id, rel_path, staging_path, problem.reason)
        if root.remote or _row_has_remote_origin(row) or (str(row["encode_host_key"] or "").strip() and not root_probe.is_dir):
            return _record(
                "remote_only_or_unreachable",
                item_id,
                rel_path,
                staging_path,
                "The staged output is configured on a remote host but is not reachable from this host.",
            )
        return _record("missing", item_id, rel_path, staging_path, "The recorded staged output is missing.")
    if not probe.is_file:
        return _record("missing", item_id, rel_path, staging_path, "The recorded staged output is not a regular file.")
    if not stage_stat_matches(row, stat_result):
        return _record(
            "drifted",
            item_id,
            rel_path,
            staging_path,
            "The local staged output no longer matches the recorded size or modification time.",
        )
    # A size-only miss recorded by the encoder still needs its normal check before anyone can judge it.
    validation_passed = (
        None
        if awaits_check_after_final_size_miss(row["validation_json"])
        else staged_validation_passed(row["validation_json"])
    )
    size_prediction = held_size_prediction(row["validation_json"])
    if size_prediction is not None:
        return replace(
            _record(
                "size_held",
                item_id,
                rel_path,
                staging_path,
                "The finished file is far smaller than its sample predicted and waits for the owner.",
            ),
            size_prediction=size_prediction,
        )
    if validation_passed is False:
        return _record("validation_failed", item_id, rel_path, staging_path, "The compressed file didn't pass its check.")
    if (validation_passed is not True or row["validated_at"] is None
            or _parsed_validation(row["validation_json"]).get("prepared_container_repair")):
        return _record("unvalidated", item_id, rel_path, staging_path, "The staged output has not passed machine validation.")
    if status != "validated":
        return _record(
            "unvalidated",
            item_id,
            rel_path,
            staging_path,
            "Validation evidence does not agree with the library item's workflow state.",
        )
    return _record("promotable", item_id, rel_path, staging_path, "Validated staged output is ready for promotion.")


@dataclass(frozen=True, slots=True)
class _StagingRoot:
    path: Path
    remote: bool


def _configured_staging_roots(config: MediaforceConfig) -> tuple[_StagingRoot, ...]:
    configured_root = str(config.media.get("staging_root") or "").strip()
    roots = [_StagingRoot(_normalized_path(config.staging_root), remote=False)] if configured_root else []
    for host in config.remote_hosts:
        # A host without its own staging root shares the controller's, which is already listed.
        configured_host_root = str(host.get("staging_root") or "").strip()
        if not configured_host_root:
            continue
        host_root = _normalized_path(configured_host_root)
        if any(root.path == host_root for root in roots):
            continue
        roots.append(_StagingRoot(host_root, remote=True))
    return tuple(roots)


def _staging_root_for_path(path: Path, roots: tuple[_StagingRoot, ...]) -> _StagingRoot | None:
    normalized_path = _normalized_path(path)
    return next((root for root in roots if _is_relative_to(normalized_path, root.path)), None)


def _discover_untracked_outputs(
        scope: MediaScope,
        staging_roots: tuple[_StagingRoot, ...],
        *,
        output_suffix: str,
        tracked_paths: set[Path],
) -> tuple[list[StagedIntegrityRecord], bool, int]:
    records: list[StagedIntegrityRecord] = []
    entries_scanned = 0
    for root in staging_roots:
        scope_root = _normalized_path(root.path / Path(scope.prefix))
        if not _is_relative_to(scope_root, root.path):
            return records, True, entries_scanned
        candidates, root_truncated = _bounded_files(
            scope_root,
            limit=max(0, MAX_DISCOVERY_ENTRIES - entries_scanned),
            output_suffix=output_suffix,
        )
        for candidate in candidates:
            entries_scanned += 1
            normalized_candidate = _normalized_path(candidate)
            if normalized_candidate in tracked_paths:
                continue
            if candidate.name.lower() in _IGNORED_DISCOVERY_NAMES:
                continue
            rel_path = str(candidate.relative_to(root.path))
            if candidate.name.lower().startswith(_RETAINED_OUTPUT_PREFIX):
                records.append(_record(
                    "retained",
                    None,
                    rel_path,
                    str(candidate),
                    "An operator retained this untracked output for incident review. It is not part of promotion.",
                ))
                continue
            if _is_temporary_path(candidate):
                records.append(_record(
                    "partial_or_temporary",
                    None,
                    rel_path,
                    str(candidate),
                    "Discovered a partial or temporary artifact under a configured staging root.",
                ))
                continue
            records.append(_record(
                "orphaned",
                None,
                rel_path,
                str(candidate),
                "Discovered an untracked staged output under a configured staging root.",
            ))
        if root_truncated or entries_scanned >= MAX_DISCOVERY_ENTRIES:
            return records, True, entries_scanned
    return records, False, entries_scanned


def _bounded_files(root: Path, *, limit: int, output_suffix: str) -> tuple[list[Path], bool]:
    probe = probe_media_path(root)
    if not probe.is_dir:
        return [], probe.unavailable
    files: list[Path] = []
    pending = [root]
    incomplete = False
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name.startswith("."):
                                continue
                            pending.append(path)
                        elif entry.is_file(follow_symlinks=False) or entry.is_symlink():
                            if path.suffix.lower() != output_suffix.lower() and not _is_temporary_path(path):
                                continue
                            if len(files) >= limit:
                                return files, True
                            files.append(path)
                    except OSError:
                        incomplete = True
                        continue
        except OSError:
            incomplete = True
            continue
    return files, incomplete


def _record(
        disposition: IntegrityDisposition,
        item_id: int | None,
        rel_path: str | None,
        staging_path: str | None,
        detail: str,
) -> StagedIntegrityRecord:
    return StagedIntegrityRecord(
        disposition=disposition,
        item_id=item_id,
        rel_path=rel_path,
        staging_path=staging_path,
        code=_disposition_code(disposition),
        next_action=_next_action(disposition),
        detail=detail,
    )


def _disposition_code(disposition: IntegrityDisposition) -> str:
    return f"staged_integrity_{disposition}"


def _next_action(disposition: IntegrityDisposition) -> str:
    return {
        "promotable": "promote_output",
        "tracked": "none",
        "unvalidated": "validate_output",
        "validation_failed": "inspect_validation_failure",
        "size_held": "keep_or_remake_output",
        "missing": "recreate_staged_output",
        "drifted": "revalidate_or_recreate_output",
        "orphaned": "inspect_untracked_output",
        "partial_or_temporary": "wait_or_inspect_temporary_output",
        "remote_only_or_unreachable": "restore_staging_access",
        "not_started": "queue_encode",
        "retained": "release_retained_output",
    }[disposition]


def _row_has_remote_origin(row: DBRow) -> bool:
    return str(row["encode_media_access"] or "").strip() == "stream"


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _is_temporary_path(path: Path) -> bool:
    name = path.name.lower()
    return (
        name.startswith(".")
        or name.endswith(_TEMPORARY_SUFFIXES)
        or any(marker in name for marker in _TEMPORARY_MARKERS)
    )


def _normalized_path(path: Path | str | None) -> Path:
    return Path(path or "").expanduser().resolve(strict=False)


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _record_sort_key(record: StagedIntegrityRecord) -> tuple[str, str, int]:
    return record.rel_path or "", record.staging_path or "", record.item_id or -1
