"""Facts for the Mac app's page for one show season, movie or folder, and its episode player.

The page shows every file with where it has got, its size before and after, and whether its original
backup is still there to compare against. The server sends states and codes; the app words them. The
player streams each file a few seconds at a time; see player_stream.
"""

import json
from dataclasses import asdict
from datetime import UTC, datetime
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import literal, select

from mediaforce.core.media_storage import probe_media_path
from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient, open_readonly_db
from mediaforce.core.db_tables import library_items, motion_keep_decisions, staged_artifacts
from mediaforce.core.type_defs import int_value
from mediaforce.library.candidate_selection import candidate_hold_deadline, encode_candidate_decisions, scope_lifecycle_payload_from_decisions, \
    workflow_eligibility
from mediaforce.library.movie_workflow import classify_movie_path, missing_movie_state
from mediaforce.library.picture_damage import current_picture_check
from mediaforce.library.media_scopes import EPISODE_NUMBER, MediaScope, catalog_media_names, resolve_media_scope
from mediaforce.library.replacement_state import replacement_notice_state, replacement_requests, replacement_state, requested_movie_folders
from mediaforce.tuning.target_size_search import NO_QUALITY_SAFE_CANDIDATE
from mediaforce.library.motion_holds import compressible_motion_files, queue_motion_holds
from mediaforce.library.motion_keep_state import library_item_source_sql, title_is_kept
from mediaforce.library.staged_validation import staged_validation_outcome
from mediaforce.library.workflow_state import build_folder_workflow_state
from mediaforce.web.runtime.app_window import season_identity
from mediaforce.web.runtime.completed_runtime import confirmed_originals_removed_item_ids
from mediaforce.core.db_tables import season_redos
from mediaforce.encoding.encode_queue import load_active_encode_jobs_for_prefix
from mediaforce.web.runtime.title_choice import TITLE_KINDS
from mediaforce.web.runtime.season_redo import cartoon_redo_approval, redo_start_blocker
from mediaforce.web.runtime.kind_approvals import movie_queue_facts
from mediaforce.web.runtime.production_approval import LoadCalibrationState
from mediaforce.web.runtime.episode_progress import load_season_episode_progress

PLAYER_SIDES = ("compressed", "original")


def item_payload(
        config: MediaforceConfig,
        prefix: str,
        *,
        sound: Callable[[str], dict[str, Any] | None],
        load_calibration_state: LoadCalibrationState | None = None,
        computers: Callable[[DBClient, MediaforceConfig], list[dict[str, Any]]] | None = None,
        watch_file: Callable[[Path], None] = lambda _: None,
        now: datetime | None = None,
) -> dict[str, Any] | None:
    """Everything the item page shows for this prefix, or None when it names nothing in the library."""
    now = now or datetime.now(UTC)
    with open_readonly_db(config.paths.db_path) as connection:
        scope = resolve_media_scope(connection, prefix, library_types=config.library_type_map)
        decisions = encode_candidate_decisions(connection, config, prefixes=[scope.prefix], now=now)
        motion_holds = queue_motion_holds(connection, decisions)
        workflow = build_folder_workflow_state(
            connection,
            scope.prefix,
            candidate_eligibility=workflow_eligibility(decisions, motion_holds),
            library_types=config.library_type_map,
        )
        title_kept = bool(connection.scalar(select(title_is_kept(literal(scope.prefix)))))
        movie_requested = scope.kind == "movie_title" and scope.prefix in requested_movie_folders(connection, [scope.prefix])
        requests = replacement_requests(connection, [item.item_id for item in workflow.items])
        items = [item for item in workflow.items if item.state != "missing" or item.item_id in requests]
        if not items:
            return None
        episodes = {
            episode["rel_path"]: episode
            for episode in load_season_episode_progress(connection, items, config=config)
        }
        ids = [item.item_id for item in items]
        queue = (movie_queue_facts(connection, config, scope.prefix, ids, load_calibration_state, now=now.timestamp(),
                                  computers=computers(connection, config) if computers else ())
                 if not title_kept and scope.kind in {"movie_title", "movie_file"} and load_calibration_state is not None else None)
        sources = {row.id: row for row in connection.execute(select(
            library_items.c.id, library_items.c.size_bytes, library_item_source_sql().label("fingerprint"),
            library_items.c.discovered_at, library_items.c.source_path, library_items.c.duration_seconds,
            library_items.c.fingerprint.label("stat_fingerprint"),
        ).where(library_items.c.id.in_(ids)))}
        stages = {
            int(row["library_item_id"]): row
            for row in connection.execute(select(
                staged_artifacts.c.library_item_id,
                staged_artifacts.c.promoted_at,
                staged_artifacts.c.source_size_bytes,
                staged_artifacts.c.archived_source_path,
                staged_artifacts.c.staging_path,
                staged_artifacts.c.staging_size_bytes,
                staged_artifacts.c.validation_json,
            ).where(staged_artifacts.c.library_item_id.in_(ids))).mappings()
        }
        redo_row = connection.execute(select(season_redos).where(season_redos.c.prefix == scope.prefix)).mappings().first()
        remaining = json.loads(redo_row["remaining_json"]) if redo_row and redo_row["remaining_json"] else {}
        redo_facts = None
        if redo_row:
            state = redo_row["state"]
            redo_facts = {
                "state": state,
                "active": state == "running" and bool(load_active_encode_jobs_for_prefix(connection, scope.prefix)),
                "approved": cartoon_redo_approval(config, scope.prefix) is not None,
                "start_blocker": redo_start_blocker(connection, config, scope.prefix, state),
            }
        kept = {
            int(item_id): str(reason)
            for item_id, reason in connection.execute(
                select(motion_keep_decisions.c.library_item_id, motion_keep_decisions.c.reason_code)
                .join(library_items, motion_keep_decisions.c.library_item_id == library_items.c.id)
                .where(library_items.c.id.in_(ids), motion_keep_decisions.c.source_fingerprint == library_item_source_sql())
            )
        }
        motion_choices = motion_holds.as_is | compressible_motion_files(connection, list(kept)).keys()
        removed = confirmed_originals_removed_item_ids(connection)
        lifecycle = scope_lifecycle_payload_from_decisions(scope.prefix, decisions, motion_holds)
        file_name = catalog_media_names(connection, config.library_type_map)
        names = {item.rel_path: file_name(item.rel_path) for item in items}
        title = scope.display_title(file_name)
        sound_facts = sound(scope.prefix) if scope.domain == "tv" else None
    movie_decisions = {decision.item_id: decision for decision in decisions} if scope.domain == "movie" else {}
    can_compress = scope.root in config.source_root_map
    arrivals: dict[tuple[str, ...], str] = {}
    missing_movie = None
    if scope.kind == "movie_title":
        members = (classify_movie_path(item.rel_path, root=scope.root) for item in items if item.state != "missing")
        missing_movie = missing_movie_state((member.role if member else None for member in members), movie_requested)
    if requests:
        for sibling in items:
            movie = movie_decisions.get(sibling.item_id)
            slot = _replacement_slot(sibling.rel_path, scope.domain)
            if slot and sibling.state != "missing" and (movie is None or movie.media_role == "feature"):
                arrivals[slot] = max(arrivals.get(slot, ""), sources[sibling.item_id].discovered_at)
    files = []
    for item in items:
        episode = episodes.get(item.rel_path) or {}
        stage = stages.get(item.item_id) or {}
        replaced = stage.get("promoted_at") is not None
        name = PurePosixPath(item.rel_path).name
        number = EPISODE_NUMBER.search(name) if scope.domain == "tv" else None
        wait_reason = episode.get("wait_reason")
        held_reason = "motion_pattern" if item.motion_held else None
        movie = movie_decisions.get(item.item_id)
        if movie is not None:
            if episode.get("stage") == "held" and not movie.production_included:
                held_reason = f"movie_{movie.media_role}" if can_compress else "browse_only"
        request = requests.get(item.item_id)
        fingerprint = sources[item.item_id].fingerprint
        replacement = replacement_state(request, fingerprint, item.state == "missing")
        if item.state == "missing":
            slot = _replacement_slot(item.rel_path, scope.domain)
            if not replacement or (request and slot and arrivals.get(slot, "") >= request["updated_at"]):
                continue
        check_original = (scope.domain in {"tv", "movie"} and can_compress and not stage and not replacement
                          and (wait_reason or {}).get("code") == NO_QUALITY_SAFE_CANDIDATE
                          and not episode.get("additional_wait_reasons"))
        source = sources[item.item_id]
        if check_original:
            watch_file(Path(source.source_path))
        picture = (current_picture_check(Path(source.source_path), source.duration_seconds or 0, source.stat_fingerprint, fingerprint)
                   if check_original else None)
        files.append({
            "library_item_id": item.item_id,
            "rel_path": item.rel_path,
            "name": name,
            "display_name": f"{names[item.rel_path]}, missing original" if item.state == "missing" else names[item.rel_path],
            "season": int(number.group(1)) if number else None,
            "episode": int(number.group(2)) if number else None,
            "stage": ("waiting" if replacement == "searched" else "needs_you") if replacement else episode.get("stage") or "not_started",
            "validation": episode.get("validation"),
            "wait_reason": wait_reason,
            "additional_wait_reasons": episode.get("additional_wait_reasons", []),
            "needs_file_decision": replacement != "searched" if replacement else bool(episode.get("owner_action")),
            "kept_reason": "title" if title_kept and item.state == "kept_original" else kept.get(item.item_id),
            "can_compress_as_is": not title_kept and item.item_id in motion_choices,
            "held_reason": held_reason,
            "redo_wait": (remaining.get(str(item.item_id)) or {}).get("reason"),
            "percent_complete": episode.get("percent_complete"),
            "size_question": episode.get("size_question"),
            "bytes": sources[item.item_id].size_bytes,
            "replace_fingerprint": fingerprint if replacement or (picture and picture.state == "damaged") else None,
            "extra_fingerprint": fingerprint if missing_movie and can_compress and not title_kept and not stage and
                                               item.state != "missing" and replacement in {None, "returned_extra"} else None,
            "replacement": replacement_notice_state(replacement, request),
            "replacing_extra": bool(request and request.get("purpose") == "remove_extra" and replacement),
            "picture_check": asdict(picture) if picture else None,
            "original_bytes": int(stage.get("source_size_bytes") or 0) if replaced else None,
            "original_backup": replaced and bool(stage.get("archived_source_path")) and item.item_id not in removed,
            "held_copy": _held_copy_facts(config, stage, watch_file),
        })
    files.sort(key=lambda row: (row["episode"] is None, row["season"] or 0, row["episode"] or 0, row["name"]))
    deadline = candidate_hold_deadline(decisions)
    return {
        "valid_until": deadline.isoformat() if deadline else None,
        "season_redo": redo_facts,
        "prefix": scope.prefix,
        "domain": scope.domain,
        "kind": scope.kind,
        **_identity(scope),
        "title": title,
        "parent_prefix": scope.parent_prefix,
        "files": files,
        "sound": _sound(sound_facts),
        "movie_queue": queue,
        "missing_movie": missing_movie,
        "leave_as_is": title_kept if scope.kind in TITLE_KINDS else None,
        "still_airing": _still_airing(lifecycle) if scope.domain == "tv" else None,
    }


def _replacement_slot(rel_path: str, domain: str) -> tuple[str, ...]:
    path = PurePosixPath(rel_path)
    if domain == "movie" and len(path.parts) > 2:
        return path.parts[:2]
    episode = EPISODE_NUMBER.search(path.name)
    return (*path.parent.parts, *episode.groups()) if domain == "tv" and episode else ()


def _identity(scope: MediaScope) -> dict[str, Any]:
    """The show and season a page is about: a season names both, a whole show names only itself."""
    if scope.kind == "tv_season":
        return season_identity(scope.prefix)
    if scope.kind == "tv_series":
        return {"show": scope.title, "show_prefix": scope.prefix, "season": None}
    return {"show": None, "season": None}


def _sound(facts: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not facts:
        return None
    return {
        "show_prefix": facts.get("show_prefix"),
        "current": facts.get("current"),
        "options": [option.get("key") for option in facts.get("options") or []],
    }


def _still_airing(lifecycle: Mapping[str, Any]) -> dict[str, Any] | None:
    if not lifecycle.get("series_prefix"):
        return None
    return {
        "series_prefix": lifecycle["series_prefix"],
        "mode": lifecycle.get("policy_mode") or "auto",
        "airing": {"active": True, "ended": False}.get(str(lifecycle.get("provider_state") or "")),
    }


def player_source(config: MediaforceConfig, library_item_id: int, side: str) -> Path | None:
    if side not in PLAYER_SIDES:
        return None
    with open_readonly_db(config.paths.db_path) as connection:
        item = connection.execute(
            select(library_items.c.source_path).where(library_items.c.id == library_item_id)
        ).scalar_one_or_none()
        stage = connection.execute(
            select(
                staged_artifacts.c.promoted_at,
                staged_artifacts.c.archived_source_path,
                staged_artifacts.c.staging_path,
                staged_artifacts.c.validation_json,
            ).where(staged_artifacts.c.library_item_id == library_item_id)
        ).mappings().one_or_none() or {}
    if item is None:
        return None
    return _player_sources(config, Path(str(item)), stage).get(side)


def _player_sources(config: MediaforceConfig, library_file: Path, stage: Mapping[Any, Any]) -> dict[str, Path]:
    """Each side that can play now: a held copy against the file as it is, or a replaced file's copy and backup."""
    if _waits_on_held_copy(stage):
        sides: dict[str, Path | None] = {"compressed": _scoped_held_copy(config, stage), "original": library_file}
    elif stage.get("promoted_at") is not None:
        backup = stage.get("archived_source_path")
        sides = {"compressed": library_file, "original": Path(str(backup)) if backup else None}
    else:
        sides = {"original": library_file}
    playable: dict[str, Path] = {}
    for side, path in sides.items():
        if path is not None and probe_media_path(path).is_file:
            playable[side] = path
    return playable


def _waits_on_held_copy(stage: Mapping[Any, Any]) -> bool:
    """An unpublished copy held only because it came out far smaller than predicted."""
    return stage.get("promoted_at") is None and staged_validation_outcome(stage.get("validation_json")) == "size_held"


def _scoped_held_copy(config: MediaforceConfig, stage: Mapping[Any, Any]) -> Path | None:
    staging_path = str(stage.get("staging_path") or "")
    if not staging_path:
        return None
    path = Path(staging_path)
    return path if _inside_staging_root(config, path) else None


def _inside_staging_root(config: MediaforceConfig, path: Path) -> bool:
    resolved = path.resolve()
    roots = {config.staging_root_for_host(host).expanduser().resolve() for host in [None, *config.remote_hosts]}
    return any(resolved.is_relative_to(root) for root in roots)


def _held_copy_facts(
    config: MediaforceConfig, stage: Mapping[Any, Any], watch_file: Callable[[Path], None],
) -> dict[str, Any] | None:
    """For a held file, its unpublished copy's size and whether the player can still show it."""
    if not _waits_on_held_copy(stage):
        return None
    size = stage.get("staging_size_bytes")
    path = _scoped_held_copy(config, stage)
    if path is not None:
        watch_file(path)
    probe = probe_media_path(path) if path is not None else None
    problem = probe.problem if probe is not None else None
    return {"bytes": None if size is None else int_value(size), "present": probe is not None and probe.is_file,
            **({"waiting_reason": problem.reason} if problem else {})}
