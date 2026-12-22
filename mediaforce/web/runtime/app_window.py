from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import ColumnElement, Select, case, func, or_, select

from mediaforce.library.replacement_state import replacements_needing_attention
from mediaforce.library.season_redo import redo_item_ids
from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient, DBRow
from mediaforce.core.schedule_deadline import parse_schedule_close_deadline
from mediaforce.core.db_tables import (
    calibration_jobs, encode_jobs, item_events, kept_titles, library_items, motion_keep_decisions, source_admissions, source_versions, staged_artifacts,
)
from mediaforce.encoding.duration_estimate import (
    estimate_encode_job_duration, estimate_fits_before_schedule_close, load_encode_duration_samples,
)
from mediaforce.encoding.encode_queue import (
    RUNNABLE_ENCODE_JOB_KINDS, count_pending_encode_work, list_encode_jobs, load_queue_state,
)
from mediaforce.library.calculation_reuse import LibraryCalculations, reuse_library_calculation
from mediaforce.library.candidate_selection import CandidateDecision, MotionHolds, SEASON_PATTERN, project_candidates, workflow_eligibility
from mediaforce.library.background_work import background_work_is_paused
from mediaforce.library.evidence_queue import original_check_wait_reasons, paused_check_folders
from mediaforce.library.item_presence import LIBRARY_ITEM_PRESENT
from mediaforce.library.media_scopes import (
    CatalogName, MediaScopeConflict, catalog_media_names, media_scope_from_prefix, resolve_media_scopes,
)
from mediaforce.library.source_evidence import HISTORICAL_OUTPUT_PROFILES, current_admission_filter, current_owner_admissions_query
from mediaforce.library.workflow_state import ENCODE_CANDIDATE_STATUSES, build_folder_workflow_states_for_scopes, unfinished_file_states
from mediaforce.library.other_profiles import other_group_scope_for_rel_path
from mediaforce.library.motion_holds import queue_motion_holds
from mediaforce.web.runtime.episode_progress import load_season_episode_progress
from mediaforce.library.motion_keep_state import kept_original_clause, library_item_source_sql
from mediaforce.web.runtime.completed_runtime import confirmed_originals_removed_item_ids
from mediaforce.web.runtime.encode_runtime import _encode_job_estimate_items, _encode_job_library_key, _host_allows_library
from mediaforce.web.runtime.host_runtime import running_encode_counts_by_host
from mediaforce.web.runtime.host_status import is_awaiting_first_check
from mediaforce.web.runtime.page_state import PageStateSources, SAMPLE_RUNNING_STATUSES, SAMPLE_WAITING_STATUSES, card_page_states, title_workflow

SCHEMA_VERSION = 1
RECENT_SEASON_LIMIT = 12
BIGGEST_TITLE_LIMIT = 10
EVENT_LIMIT = 12
PROMOTED = "promoted"
EVENT_KINDS = (
    "encoding_completed",
    "encoding_failed",
    "encoding_stopped",
    "validation_completed",
    "promotion_completed",
)
WORKING_COMPUTER_STATES = frozenset({"ready", "busy"})
# Files directly in a show's folder: counted with the show, but not part of any season Mediaforce can work on.
NOT_IN_SEASON_FOLDER = "not_in_season_folder"
# A season with no file left to compress that is not finished either, such as one whose files all stay original.
NO_WORK = "no_work"
FIRST_SAMPLE_UNDERWAY_STATUSES = SAMPLE_RUNNING_STATUSES | SAMPLE_WAITING_STATUSES | {"not_started"}


@dataclass(slots=True)
class _Item:
    item_id: int
    rel_path: str
    kind: str
    size_bytes: int
    status: str
    file_name: Callable[[str], str]
    # Read for every item several times per window, so each path is split once.
    parts: tuple[str, ...] = field(init=False)
    show_prefix: str | None = field(init=False)
    season_prefix: str | None = field(init=False)

    def __post_init__(self) -> None:
        self.parts = PurePosixPath(self.rel_path).parts
        self.show_prefix = "/".join(self.parts[:2]) if self.kind == "tv" and len(self.parts) >= 3 else None
        self.season_prefix = "/".join(self.parts[:3]) if self.kind == "tv" and len(self.parts) >= 4 else None

    @property
    def promoted(self) -> bool:
        return self.status == PROMOTED

    @property
    def title_prefix(self) -> str | None:
        if self.kind == "tv":
            return self.show_prefix
        if len(self.parts) < 2:
            return None
        return "/".join(self.parts[:2]) if self.kind == "movie" else self.rel_path

    @property
    def title(self) -> str:
        if self.kind == "tv" or (self.kind == "movie" and len(self.parts) > 2):
            return self.parts[1]
        return self.file_name(self.rel_path)


@dataclass(slots=True)
class _Promotion:
    bytes_saved: int
    promoted_at: str | None
    source_size_bytes: int
    has_backup: bool


@dataclass(slots=True)
class _Season:
    prefix: str
    item_ids: list[int] = field(default_factory=list)


LibraryQuestionRows = tuple[list[dict[str, Any]], list[dict[str, Any]]]


def app_window_payload(
        connection: DBClient,
        *,
        library_types: Mapping[str, str],
        season_cards: Iterable[Mapping[str, Any]],
        computers: Iterable[Mapping[str, Any]],
        controller_storage: Mapping[str, Any],
        storage_admits_work: bool,
        observed_at: datetime,
        production_roots: Collection[str] | None = None,
        kinds: Iterable[Mapping[str, Any]] = (),
        library_questions: Callable[[list[_Item], set[str]], LibraryQuestionRows] | None = None,
        sample_retries: Callable[[list[Mapping[str, Any]]], Collection[str]] | None = None,
        file_sample_cards: Callable[[set[str]], list[dict[str, Any]]] | None = None,
        library: bool = False,
) -> dict[str, Any]:
    items = _present_items(connection, library_types)
    cards = [card for card in season_cards if card.get("prefix")]
    kinds = list(kinds)
    unfinished = [item for item in items if item.kind != "tv" and not item.promoted]
    file_name = catalog_media_names(connection, library_types)
    replacements = replacements_needing_attention(connection)
    for replacement in replacements:
        path = replacement["path"]
        replacement["display_name"] = file_name(path)
    file_questions, title_rows = library_questions(unfinished, {row["path"] for row in replacements}) if library_questions else ([], [])
    title_cards = [{**file_identity(row["prefix"], row["title"], library_types[row["prefix"].partition("/")[0]]),
                    "page_state": row["page_state"]} for row in title_rows]
    sample_cards = [*cards, *title_cards]
    if file_sample_cards is not None:
        title_prefixes = {card["prefix"] for card in title_cards}
        sample_cards.extend(file_sample_cards(title_prefixes))
    remaking_samples = sample_retries(sample_cards) if sample_retries else ()
    pending_kinds = [{key: kind[key] for key in ("kind", "sample_season", "sample_status", "sample_ready", "one_time", "sample_start_prefix") if key in kind}
                     for kind in kinds if kind.get("needs_you")]
    settings_by_kind = {kind["kind"]: bool(kind["settings"]) and not kind.get("one_time") for kind in kinds if "settings" in kind}
    for kind in pending_kinds:
        if kind["kind"] in settings_by_kind:
            kind["settings_available"] = settings_by_kind[kind["kind"]]
        if kind["sample_season"] in remaking_samples:
            kind["sample_status"] = "retry_backoff"
    pending_kinds = [kind for kind in pending_kinds if _kind_asks_the_director(kind)]
    kind_samples = {kind["sample_season"] for kind in pending_kinds
                    if kind["sample_season"] and (kind.get("sample_ready", True) or kind.get("sample_status") in {"failed", "stopped", "needs_attention", "missing_clips", "choose_size"})}
    samples = _samples(sample_cards, include_approved=library)
    waiting_samples = {sample["prefix"] for sample in samples["waiting_on_you"]}
    season_decisions = (_season_decision(card) for card in cards if card["prefix"] not in waiting_samples)
    samples["waiting_on_you"] = [sample for sample in samples["waiting_on_you"]
                                 if sample["prefix"] not in kind_samples and sample["prefix"] not in remaking_samples]
    events = _events(connection, library_types, file_name)
    promotions = _promotions(connection)
    kept = _kept_original_rows(connection, items, promotions)
    if library:
        return {
            "library": _library_totals(items),
            "events": events,
            "approved_not_started": samples["approved_not_started"],
            "biggest_not_started": _biggest_not_started(
                connection, items, kept, samples["waiting_on_you"], library_types.keys() if production_roots is None else production_roots,
            ),
        }
    finished = _finished_seasons(items, promotions, _seasons(items), kept)
    computers = list(computers)
    deadlines: list[datetime] = []
    short_windows = _computers_whose_window_fits_no_waiting_file(
        connection, computers, now=observed_at, deadlines=deadlines,
    )
    computer_states = [_computer(row, window_too_short=row.get("key") in short_windows) for row in computers]
    payload = {
        "schema_version": SCHEMA_VERSION,
        "observed_at": observed_at.isoformat(timespec="seconds"),
        "work": {
            **_work(connection, controller_storage, storage_admits_work, computer_states, library_types, {item.rel_path: item for item in items if item.kind != "tv"}),
            "kinds_needing_you": pending_kinds,
            "replacement_problems": replacements,
            "files_needing_you": file_questions,
            "animation_failures": [{"prefix": title["prefix"], "reason": title["error"]} for group in kinds
                                  for title in group.get("animation_titles", []) if title.get("error")],
            "seasons_needing_you": [decision for decision in season_decisions if decision is not None],
        },
        "space_saved": _space_saved(items, promotions, finished, observed_at, kept, include_history=False),
        "recently_finished_seasons": finished[:RECENT_SEASON_LIMIT],
        "recently_finished": _recently_finished(items, finished, promotions, kept, file_name),
        "samples": samples,
        "computers": computer_states,
        "last_change": events[0] if events else None,
        "original_backups": _original_backups(connection, promotions),
        "kept_original": _kept_original(kept, [*cards, *title_cards]),
    }
    for row in computers:
        for key in ("schedule_closes_at", "schedule_next_opens_at", "cooldown_until"):
            deadline = parse_schedule_close_deadline(row.get(key))
            if deadline is not None and deadline > observed_at:
                deadlines.append(deadline)
    payload["valid_until"] = min(deadlines).isoformat() if deadlines else None
    payload["work"]["titles_needing_you"] = titles_needing_you(payload, (_title_row(row) for row in title_rows if row["prefix"] not in remaking_samples))
    return payload


def space_saved_facts(connection: DBClient, library_types: Mapping[str, str], observed_at: datetime) -> dict[str, Any]:
    items = _present_items(connection, library_types)
    promotions = _promotions(connection)
    kept = _kept_original_rows(connection, items, promotions)
    finished = _finished_seasons(items, promotions, _seasons(items), kept)
    return {
        "observed_at": observed_at.isoformat(timespec="seconds"),
        "valid_until": (observed_at.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).isoformat(),
        "space_saved": _space_saved(items, promotions, finished, observed_at, kept, include_history=True),
        "original_backups": _original_backups(connection, promotions),
    }


def _season_decision(card: Mapping[str, Any]) -> dict[str, Any] | None:
    state = card.get("page_state") or {}
    if not state.get("needs_you"):
        return None
    season = _tv_season(season_identity(str(card["prefix"])), card)
    if season["state"] == "making_season":
        if season["action"] != "review_files":
            return None
        season.update(state="needs_help", tone="attention")
    return season


def _kind_asks_the_director(kind: Mapping[str, Any]) -> bool:
    return bool(kind.get("settings_available") or kind.get("sample_ready")
                or kind.get("sample_status") not in FIRST_SAMPLE_UNDERWAY_STATUSES)


def _present_items(
        connection: DBClient, library_types: Mapping[str, str], *, media_roots: Collection[str] | None = None,
) -> list[_Item]:
    query = select(
        library_items.c.id,
        library_items.c.rel_path,
        library_items.c.media_root,
        library_items.c.size_bytes,
        library_items.c.status,
    ).where(LIBRARY_ITEM_PRESENT)
    if media_roots is not None:
        query = query.where(library_items.c.media_root.in_(media_roots))
    rows = connection.execute(query).mappings()
    file_name = catalog_media_names(connection, library_types)
    return [
        _Item(
            file_name=file_name,
            item_id=int(row["id"]),
            rel_path=str(row["rel_path"]),
            kind=library_types.get(str(row["media_root"]), "other"),
            size_bytes=int(row["size_bytes"] or 0),
            status=row["status"],
        )
        for row in rows
    ]


def _promotions(connection: DBClient) -> dict[int, _Promotion]:
    rows = connection.execute(
        select(
            staged_artifacts.c.library_item_id,
            staged_artifacts.c.bytes_saved,
            staged_artifacts.c.promoted_at,
            staged_artifacts.c.source_size_bytes,
            staged_artifacts.c.archived_source_path,
        ).where(staged_artifacts.c.promoted_at.is_not(None))
    ).mappings()
    return {
        int(row["library_item_id"]): _Promotion(
            bytes_saved=int(row["bytes_saved"] or 0),
            promoted_at=row["promoted_at"],
            source_size_bytes=int(row["source_size_bytes"] or 0),
            has_backup=bool(row["archived_source_path"]),
        )
        for row in rows
    }


def _kept_original_rows(connection: DBClient, items: list[_Item], promotions: Mapping[int, _Promotion]) -> dict[int, Mapping[str, Any]]:
    rows = connection.execute(
        select(
            motion_keep_decisions.c.library_item_id,
            motion_keep_decisions.c.prefix,
            motion_keep_decisions.c.reason_code,
            motion_keep_decisions.c.kept_at,
        )
        .select_from(motion_keep_decisions.join(library_items, motion_keep_decisions.c.library_item_id == library_items.c.id))
        .where(LIBRARY_ITEM_PRESENT, motion_keep_decisions.c.source_fingerprint == library_item_source_sql())
    ).mappings()
    kept: dict[int, Mapping[str, Any]] = {int(row["library_item_id"]): row for row in rows}
    titles = dict(connection.execute(select(kept_titles.c.prefix, kept_titles.c.kept_at)).all())
    if titles:
        for item in items:
            prefix = item.title_prefix
            if prefix in titles and item.status not in {PROMOTED, "encoding"} and item.item_id not in promotions:
                kept[item.item_id] = {"prefix": item.season_prefix or prefix, "reason_code": "title", "kept_at": titles[prefix]}
    return kept


def _seasons(items: list[_Item]) -> dict[str, _Season]:
    seasons: dict[str, _Season] = {}
    for item in items:
        prefix = item.season_prefix
        if prefix is not None:
            seasons.setdefault(prefix, _Season(prefix)).item_ids.append(item.item_id)
    return seasons


def season_identity(prefix: str) -> dict[str, Any]:
    parts = PurePosixPath(prefix).parts
    match = SEASON_PATTERN.match(parts[2]) if len(parts) >= 3 else None
    return {
        "prefix": prefix,
        "show_prefix": "/".join(parts[:2]),
        "show": parts[1] if len(parts) >= 2 else prefix,
        "season_folder": parts[2] if len(parts) >= 3 else None,
        "season": int(match.group(1)) if match else None,
    }


def file_identity(prefix: str, title: str, media_type: str) -> dict[str, Any]:
    return {"prefix": prefix, "show": title, "show_prefix": "/".join(prefix.split("/")[:2]) if media_type == "movie" else prefix,
            "media_type": media_type, "season": None, "season_folder": None}


def _tv_show_prefixes(items: Iterable[_Item]) -> set[str]:
    """The shows the sidebar counts and the TV shows page lists, so the two always agree."""
    return {item.show_prefix for item in items if item.show_prefix}


def sample_remake_state() -> dict[str, Any]:
    return {"key": "sample_waiting", "tone": "active", "needs_you": False, "wait_detail": "Mediaforce will make its sample again."}


def tv_title_facts(
        connection: DBClient,
        *,
        library_types: Mapping[str, str],
        season_cards: Iterable[Mapping[str, Any]],
        remaking_samples: Collection[str] = (),
) -> dict[str, Any]:
    tv_roots = [root for root, library_type in library_types.items() if library_type == "tv"]
    items = _present_items(connection, library_types, media_roots=tv_roots)
    cards = [card for card in season_cards if card.get("prefix")]
    carded = {str(card["prefix"]) for card in cards}
    loose: dict[str, list[_Item]] = defaultdict(list)
    uncarded: dict[str, list[_Item]] = defaultdict(list)
    for item in items:
        if item.show_prefix and item.season_prefix is None:
            loose[item.show_prefix].append(item)
        elif item.season_prefix and item.season_prefix not in carded:
            uncarded[item.season_prefix].append(item)
    shows: dict[str, list[tuple[dict[str, Any], Mapping[str, Any]]]] = {prefix: [] for prefix in _tv_show_prefixes(items)}
    for card in cards + [_season_without_work(prefix, season_items) for prefix, season_items in uncarded.items()]:
        if card["prefix"] in remaking_samples:
            card = {**card, "page_state": sample_remake_state()}
        identity = season_identity(str(card["prefix"]))
        shows.setdefault(identity["show_prefix"], []).append((identity, card))
    listed = [_tv_show(show_prefix, seasons, loose.get(show_prefix, [])) for show_prefix, seasons in shows.items()]
    return {"shows": sorted(listed, key=lambda show: (-show["bytes"], show["show"]))}


# Season cards only cover seasons with files left to compress, so a season with none left is told from its files.
def _season_without_work(prefix: str, items: list[_Item]) -> dict[str, Any]:
    finished = all(item.promoted for item in items)
    return {
        "prefix": prefix,
        "item_count": len(items),
        "total_size_bytes": sum(item.size_bytes for item in items),
        "projected_reclaim_bytes": 0,
        "page_state": {"key": "finished", "tone": "success"} if finished else {"key": NO_WORK, "tone": "quiet"},
    }


def _tv_show(
        show_prefix: str, seasons: list[tuple[dict[str, Any], Mapping[str, Any]]], loose: list[_Item],
) -> dict[str, Any]:
    cards = [card for _, card in seasons]
    loose_bytes = sum(item.size_bytes for item in loose)
    return {
        "show_prefix": show_prefix,
        "show": PurePosixPath(show_prefix).parts[-1],
        "season_count": len(seasons),
        "episode_count": sum(int(card.get("item_count") or 0) for card in cards) + len(loose),
        "bytes": sum(int(card.get("total_size_bytes") or 0) for card in cards) + loose_bytes,
        "estimated_saved_bytes": None if any(_estimated_saved_bytes(card) is None for card in cards)
        else sum(int(card.get("projected_reclaim_bytes") or 0) for card in cards),
        "loose_files": {"state": NOT_IN_SEASON_FOLDER, "episode_count": len(loose), "bytes": loose_bytes} if loose else None,
        "seasons": [
            _tv_season(identity, card)
            for identity, card in sorted(seasons, key=lambda season: (season[0]["season"] is None, season[0]["season"] or 0, season[0]["prefix"]))
        ],
    }


def _tv_season(identity: Mapping[str, Any], card: Mapping[str, Any]) -> dict[str, Any]:
    state = card.get("page_state") or {}
    lifecycle = card.get("lifecycle") or {}
    return {
        "prefix": identity["prefix"],
        "season": identity["season"],
        **_page_state_fields(state),
        "episode_count": int(card.get("item_count") or 0),
        "bytes": int(card.get("total_size_bytes") or 0),
        # An approved season whose action only starts motion-pattern checks says so, not that it compresses now.
        "checks_only": state.get("key") == "ready_to_make"
        and lifecycle.get("eligible_candidate_count") == 0
        and int(lifecycle.get("motion_check_candidate_count") or 0) > 0,
    }


def _page_state_fields(state: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "state": state.get("key"),
        "wait_detail": state.get("wait_detail"),
        "action": state.get("primary_action"),
        "failure": state.get("failure"),
        "tone": state.get("tone"),
        "approval_source": state.get("approval_source"),
        "approval_kind": state.get("approval_kind"),
        "needs_you": bool(state.get("needs_you")),
    }


def _estimated_saved_bytes(card: Mapping[str, Any]) -> int | None:
    if card.get("details_loading"):
        return None
    workflow = card.get("workflow_state") or {}
    statuses = card.get("statuses") or {}
    if workflow.get("state") == "complete" or workflow.get("primary_lane") == "complete":
        return 0
    if card.get("item_count") and statuses.get("promoted") == card["item_count"]:
        return 0
    if card.get("estimate_unavailable_count") or card.get("projected_reclaim_bytes") is None:
        return None
    return int(card["projected_reclaim_bytes"])


def catalog_title_cards(
        connection: DBClient, config: MediaforceConfig, sources: PageStateSources,
        titles: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    workflows = [(title["prefix"], title_workflow(title, title.get("workflow_state") or {}), None) for title in titles]
    states = card_page_states(connection, config, workflows, sources)
    file_name = catalog_media_names(connection, config.library_type_map)
    cards = []
    for title in titles:
        state = states[title["prefix"]]
        card: dict[str, Any] = {**title, "page_state": state}
        if title.get("scope_mode") in {"exact_file", "single_file", "folder"}:
            card["title"] = file_name(title["prefix"], folder=title["scope_mode"] == "folder")
        if state["key"] == "needs_file_choice":
            card["file_choice_names"] = {member["prefix"]: file_name(member["prefix"]) for member in title.get("members", [])
                                         if member["role"] in {"extra", "uncertain"} and (member.get("workflow_state") or {}).get("state") == "held"}
        cards.append(card)
    return cards


def _title_prefixes(paths: Iterable[str]) -> set[str]:
    return {ancestor.as_posix() for path in map(PurePosixPath, paths) for ancestor in (path, *path.parents)}


def titles_needing_you(window: Mapping[str, Any], rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    work = window["work"]
    file_titles = {row["show_prefix"] for row in work["files_needing_you"]}
    file_titles.update(_title_prefixes(problem["path"] for problem in work["replacement_problems"]))
    sample_titles = _title_prefixes(row["prefix"] for row in window["samples"]["waiting_on_you"])
    sample_titles.update(_title_prefixes(kind["sample_season"] for kind in work["kinds_needing_you"] if kind.get("sample_season")))
    waiting = []
    for row in rows:
        if not row["needs_you"]:
            continue
        reason = row.get("reason")
        if reason == "sample_review" and row["prefix"] in sample_titles:
            continue
        if not reason and row["state"] != "needs_file_choice" and row["prefix"] in file_titles:
            continue
        waiting.append({key: row[key] for key in ("prefix", "title", "bytes", "state", "action", "reason", "file_choices", "file_choice_names") if key in row})
    return waiting


def _title_row(title: Mapping[str, Any]) -> dict[str, Any]:
    state = title["page_state"]
    key = state["key"]
    row = {
        "prefix": title["prefix"], "title": title.get("title") or title["prefix"], "library": title.get("library_label"),
        "file_count": int(title.get("item_count") or 0), "bytes": int(title.get("total_size_bytes") or 0),
        "estimated_saved_bytes": _estimated_saved_bytes(title),
        **_page_state_fields(state),
    }
    if key == "needs_file_choice":
        names = title.get("file_choice_names") or {}
        row.update(file_choices=list(names), file_choice_names=names)
    elif key == "cannot_start" and title.get("promotion_conflicts"):
        row["reason"] = "destination_conflict"
    elif key == "cannot_start" and (title.get("profile_readiness") or {}).get("state") == "blocked":
        row["reason"] = "other_profile"
    elif key == "ready_to_compare" or state.get("recovery_kind") == "test":
        row["reason"] = "sample_review"
    return row


def catalog_title_facts(titles: Iterable[Mapping[str, Any]], *, truncated: bool = False) -> dict[str, Any]:
    return {
        "items": sorted((_title_row(title) for title in titles if title.get("prefix")), key=lambda row: (-row["bytes"], row["title"])),
        "truncated": truncated,
    }


def _library_totals(items: list[_Item]) -> dict[str, Any]:
    by_kind: dict[str, list[_Item]] = defaultdict(list)
    for item in items:
        by_kind[item.kind].append(item)
    tv = by_kind.get("tv", [])
    movies = by_kind.get("movie", [])
    other = [item for kind, kind_items in by_kind.items() if kind not in {"tv", "movie"} for item in kind_items]
    return {
        "tv": {
            "show_count": len(_tv_show_prefixes(tv)),
            "season_count": len({item.season_prefix for item in tv if item.season_prefix}),
            "episode_count": len(tv),
            **_size_totals(tv),
        },
        "movies": {
            "title_count": len({"/".join(item.parts[:2]) for item in movies}),
            **_size_totals(movies),
        },
        "other": {"item_count": len(other), **_size_totals(other)},
    }


def _size_totals(items: list[_Item]) -> dict[str, int]:
    return {
        "total_bytes": sum(item.size_bytes for item in items),
        "original_bytes": sum(item.size_bytes for item in items if not item.promoted),
    }


def _is_settled(item_id: int, items_by_id: Mapping[int, _Item], kept: Mapping[int, Any]) -> bool:
    return items_by_id[item_id].promoted or item_id in kept


def _finished_seasons(
        items: list[_Item],
        promotions: Mapping[int, _Promotion],
        seasons: Mapping[str, _Season],
        kept: Mapping[int, Any],
) -> list[dict[str, Any]]:
    items_by_id = {item.item_id: item for item in items}
    finished = []
    for season in seasons.values():
        if not all(_is_settled(item_id, items_by_id, kept) for item_id in season.item_ids):
            continue
        replaced = [promotions[item_id] for item_id in season.item_ids if item_id in promotions and items_by_id[item_id].promoted]
        kept_rows = [kept[item_id] for item_id in season.item_ids if item_id in kept]
        if not replaced and not kept_rows:
            continue
        settled_at = [promotion.promoted_at or "" for promotion in replaced] + [str(row["kept_at"] or "") for row in kept_rows]
        finished.append({
            **season_identity(season.prefix),
            "episode_count": len(replaced),
            "kept_original_count": len(kept_rows),
            "bytes_saved": sum(promotion.bytes_saved for promotion in replaced),
            "finished_at": max(settled_at) or None,
        })
    return sorted(finished, key=lambda finished_season: finished_season["finished_at"] or "", reverse=True)


def _ring_folders(items: list[_Item], finished_seasons: set[str], kept: Mapping[int, Any]) -> dict[str, dict[str, Any]]:
    folders: dict[str, list[_Item]] = defaultdict(list)
    for item in items:
        prefix = item.season_prefix or item.title_prefix
        if prefix and item.kind in {"movie", "tv"}:
            folders[prefix].append(item)

    result = {}
    for prefix, files in folders.items():
        first = files[0]
        name = first.parts[2] if first.season_prefix else "Files outside seasons"
        finished = prefix in finished_seasons
        if first.kind == "movie":
            finished = any(item.promoted for item in files) and all(item.promoted or item.item_id in kept for item in files)
        result[prefix] = {
            "bytes": sum(item.size_bytes for item in files),
            "show": first.show_prefix,
            "name": name if first.show_prefix else first.title,
            "finished": finished,
        }
    return result


def _space_saved(
        items: list[_Item], promotions: Mapping[int, _Promotion], finished: list[dict[str, Any]], observed_at: datetime, kept: Mapping[int, Any],
        *, include_history: bool,
) -> dict[str, Any]:
    replaced = [item for item in items if item.promoted and item.item_id in promotions]
    totals = {
        "bytes": sum(promotions[item.item_id].bytes_saved for item in replaced),
        "item_count": len(replaced),
        "episode_count": sum(1 for item in replaced if item.kind == "tv"),
        "season_count": sum(1 for season in finished if season["episode_count"]),
    }
    if not include_history:
        return totals
    today = observed_at.astimezone(UTC).date()
    monday = today - timedelta(days=today.weekday())
    weeks = {monday - timedelta(weeks=offset): 0 for offset in reversed(range(8))}
    titles: dict[str, list[_Item]] = defaultdict(list)
    published_sizes: dict[str, dict[str, int | bool]] = {}
    finished_seasons = {season["prefix"] for season in finished if season["episode_count"]}
    for item in replaced:
        promotion = promotions[item.item_id]
        folder = item.season_prefix or item.title_prefix
        if folder is not None and item.kind in {"tv", "movie"}:
            sizes = published_sizes.setdefault(folder, {"saved": 0, "compressed_before": 0, "finished_season": folder in finished_seasons})
            sizes["saved"] += promotion.bytes_saved
            sizes["compressed_before"] += item.size_bytes + promotion.bytes_saved
        if prefix := item.title_prefix:
            titles[prefix].append(item)
        try:
            published = datetime.fromisoformat(promotion.promoted_at or "")
        except ValueError:
            continue
        day = (published if published.tzinfo else published.replace(tzinfo=UTC)).astimezone(UTC).date()
        week = day - timedelta(days=day.weekday())
        if day <= today:
            weeks[week] = weeks.get(week, 0) + promotion.bytes_saved
    wins = []
    for prefix, files in titles.items():
        saved = sum(promotions[file.item_id].bytes_saved for file in files)
        if saved <= 0:
            continue
        before = sum(promotions[file.item_id].source_size_bytes or file.size_bytes + promotions[file.item_id].bytes_saved for file in files)
        wins.append({"prefix": prefix, "title": files[0].title, "media_type": files[0].kind,
                     "before": before, "after": before - saved})
    wins.sort(key=lambda win: (win["after"] - win["before"], win["prefix"]))
    return {
        **totals,
        "history": {"weeks": [{"start": week.isoformat(), "bytes": size} for week, size in sorted(weeks.items())],
                    "published_sizes": published_sizes, "ring_folders": _ring_folders(items, finished_seasons, kept),
                    "wins": wins[:3]},
    }


def _recently_finished(
        items: list[_Item], seasons: list[dict[str, Any]], promotions: Mapping[int, _Promotion], kept: Mapping[int, Any],
        file_name: Callable[[str], str],
) -> list[dict[str, Any]]:
    finished = seasons[:RECENT_SEASON_LIMIT]
    for item in items:
        if item.kind == "tv" or not item.title_prefix:
            continue
        promotion = promotions.get(item.item_id) if item.promoted else None
        decision = kept.get(item.item_id)
        if not promotion and not decision:
            continue
        finished.append({
            "prefix": item.rel_path, "media_type": item.kind,
            "episode_count": 0,
            "kept_original_count": int(not promotion),
            "bytes_saved": promotion.bytes_saved if promotion else 0,
            "finished_at": promotion.promoted_at if promotion else kept[item.item_id]["kept_at"],
        })
    recent = sorted(finished, key=lambda entry: entry["finished_at"] or "", reverse=True)[:RECENT_SEASON_LIMIT]
    for row in recent:
        if row.get("media_type") in {"movie", "other"}:
            row.update(file_identity(row["prefix"], file_name(row["prefix"]), row["media_type"]))
    return recent


def _rejected_source_versions(*reasons: str) -> Select:
    return select(source_admissions.c.version_id).where(
        source_admissions.c.tier == "unknown", current_admission_filter(),
        func.json_extract(source_admissions.c.checks_json, "$.reason").in_(reasons),
    )


def _possible_original_ids(connection: DBClient) -> set[int]:
    registered = current_owner_admissions_query().with_only_columns(library_items.c.id)
    rejected = _rejected_source_versions("historical_output_codec_or_unknown", "historical_output_encoder")
    originals = select(library_items.c.id).where(
        LIBRARY_ITEM_PRESENT,
        or_(library_items.c.video_codec.in_(HISTORICAL_OUTPUT_PROFILES["known_input_codecs"]), library_items.c.id.in_(registered)),
        func.coalesce(library_items.c.active_source_version_id, "").not_in(rejected),
    )
    return reuse_library_calculation(
        connection, "possible_original_ids", (library_items, source_versions, source_admissions),
        tuple(HISTORICAL_OUTPUT_PROFILES["known_input_codecs"]), lambda: set(connection.scalars(originals)), copy_result=set.copy,
    )


def _production_encode(origin: ColumnElement, staging_path: ColumnElement) -> ColumnElement[bool]:
    legacy_origin = case((staging_path.contains("/_calibration/", autoescape=True), "calibration"), else_="")
    return func.coalesce(origin, legacy_origin).not_in(("calibration", "cli-review"))


def _compressed_title_prefixes(connection: DBClient) -> set[str]:
    staged = select(staged_artifacts.c.library_item_id).where(or_(
        staged_artifacts.c.promoted_at.is_not(None),
        _production_encode(staged_artifacts.c.encode_origin, staged_artifacts.c.staging_path),
    ))
    details = item_events.c.details_json
    completed = select(item_events.c.library_item_id).where(or_(
        item_events.c.event_type == "promotion_completed",
        (item_events.c.event_type == "encoding_completed") & _production_encode(
            func.json_extract(details, "$.encode_origin"), func.json_extract(details, "$.staging_path"),
        ),
    ))
    outputs = select(source_versions.c.version_id).where(source_versions.c.role == "output")
    paths = select(library_items.c.rel_path).where(or_(
        library_items.c.status == PROMOTED, library_items.c.id.in_(staged.union_all(completed)),
        library_items.c.active_source_version_id.in_(outputs.union_all(_rejected_source_versions("mediaforce_stamp", "known_output_match"))),
    ))
    return reuse_library_calculation(
        connection, "compressed_title_prefixes", (library_items, staged_artifacts, item_events, source_versions, source_admissions), (),
        lambda: {"/".join(PurePosixPath(path).parts[:2]) for path in connection.scalars(paths)}, copy_result=set.copy,
    )


def _biggest_not_started(
        connection: DBClient,
        items: list[_Item],
        kept: Mapping[int, Any],
        waiting_samples: list[dict[str, Any]],
        production_roots: Collection[str],
) -> list[dict[str, Any]]:
    started = _compressed_title_prefixes(connection)
    originals = _possible_original_ids(connection) - kept.keys()
    waiting = {sample["show_prefix"]: sample["prefix"] for sample in reversed(waiting_samples)}
    titles: dict[str, list[_Item]] = defaultdict(list)
    for item in items:
        if item.kind not in {"tv", "movie"} or not item.parts or item.parts[0] not in production_roots:
            continue
        prefix = item.title_prefix
        if prefix and prefix not in started:
            titles[prefix].append(item)
    rows = []
    for prefix, members in titles.items():
        if not any(item.item_id in originals and (item.kind == "movie" or item.season_prefix) for item in members):
            continue
        first = members[0]
        row = {
            "show_prefix": prefix,
            "show": first.title,
            "media_type": first.kind,
            "episode_count": len(members) if first.kind == "tv" else 0,
            "season_count": len({item.season_prefix for item in members if item.season_prefix}),
            "bytes": sum(item.size_bytes for item in members),
            "waiting_sample_prefix": waiting.get(prefix),
        }
        rows.append(row)
    return sorted(rows, key=lambda entry: (-entry["bytes"], entry["show_prefix"]))[:BIGGEST_TITLE_LIMIT]


def library_questions(
        connection: DBClient, config: MediaforceConfig, calculations: LibraryCalculations,
        title_rows: Callable[[list[CandidateDecision], MotionHolds], list[dict[str, Any]]], files: list[_Item], replacing: set[str],
) -> LibraryQuestionRows:
    production_roots = config.source_root_map
    prefixes: set[str] = set()
    groups: dict[str, str] = {}
    for item in files:
        root = item.parts[0]
        group = other_group_scope_for_rel_path(item.rel_path, config) if item.kind == "other" else None
        if group:
            groups[item.rel_path] = group.prefix
        if root in production_roots:
            prefixes.add(group.prefix if group else root)
    with calculations.request(connection):
        try:
            decisions = project_candidates(connection, config, prefixes=sorted(prefixes)) if prefixes else []
        except MediaScopeConflict:
            scopes = resolve_media_scopes(connection, sorted(prefixes), library_types=config.library_type_map, omit_ambiguous=True)
            valid = [scope.prefix for scope in scopes]
            ambiguous = prefixes.difference(valid)
            files = [item for item in files if groups.get(item.rel_path, item.parts[0]) not in ambiguous]
            decisions = project_candidates(connection, config, prefixes=valid) if valid else []
        motion = queue_motion_holds(connection, decisions)
    file_decisions = [decision for decision in decisions if decision.row["status"] in ENCODE_CANDIDATE_STATUSES]
    items = unfinished_file_states(connection, (item.item_id for item in files), workflow_eligibility(file_decisions, motion))
    by_path = {item.rel_path: item for item in files}
    motion_choices = {item.rel_path for item in items if item.needs_motion_choice(motion.as_is)}
    waiting = []
    for file in load_season_episode_progress(connection, items, config=config):
        path = file["rel_path"]
        if path in replacing or not (file["owner_action"] or path in motion_choices):
            continue
        item = by_path[path]
        row = file_identity(path, item.file_name(path), item.kind)
        row["library_item_id"] = item.item_id
        if path in groups:
            row["show_prefix"] = groups[path]
        waiting.append(row)
    return waiting, title_rows(decisions, motion)


def library_file_sample_cards(
        connection: DBClient, config: MediaforceConfig, sources: PageStateSources, title_prefixes: set[str],
) -> list[dict[str, Any]]:
    types = config.library_type_map
    sampled = connection.execute(select(calibration_jobs.c.prefix).where(calibration_jobs.c.lane == "sample").distinct()).scalars()
    roots = {root for root in config.source_root_map if types.get(root) in {"movie", "other"}}
    sampled_prefixes = {prefix for prefix in sampled if prefix.partition("/")[0] in roots and prefix not in title_prefixes}
    if not sampled_prefixes:
        return []
    exact: set[str] = set()
    folders: set[str] = set()
    roots = {prefix.partition("/")[0] for prefix in sampled_prefixes}
    paths = connection.scalars(select(library_items.c.rel_path).where(
        LIBRARY_ITEM_PRESENT, library_items.c.media_root.in_(roots), library_items.c.status != PROMOTED,
        ~kept_original_clause(library_items.c.id),
    ))
    for path in paths:
        if path in sampled_prefixes:
            exact.add(path)
        folders.update(parent.as_posix() for parent in PurePosixPath(path).parents if parent.as_posix() in sampled_prefixes)
    scopes = [media_scope_from_prefix(prefix, match="exact_item" if prefix in exact else "descendants", library_types=types)
              for prefix in sorted(exact ^ folders)]
    if not scopes:
        return []
    workflows = build_folder_workflow_states_for_scopes(connection, scopes)
    states = card_page_states(connection, config, [(scope.prefix, workflows[scope.prefix].to_payload(), None) for scope in scopes], sources)
    file_name = catalog_media_names(connection, types)
    return [
        {**file_identity(scope.prefix, scope.display_title(file_name), scope.domain),
         "page_state": states[scope.prefix]}
        for scope in scopes
    ]


def _samples(cards: list[Mapping[str, Any]], *, include_approved: bool = True) -> dict[str, list[dict[str, Any]]]:
    waiting, approved = [], []
    for card in cards:
        state = card.get("page_state") or {}
        key = state.get("key")
        entry = {
            **({name: card[name] for name in ("prefix", "show", "show_prefix")} if "show_prefix" in card
               else season_identity(str(card["prefix"]))),
            "state": key,
            "action": state.get("primary_action"),
            "failure": state.get("failure"),
        }
        sample_judgment = key == "ready_to_compare" or (
            key == "needs_help" and state.get("recovery_kind") == "test"
        )
        if state.get("needs_you") and sample_judgment:
            waiting.append(entry)
        elif include_approved and key == "ready_to_make":
            approved.append(entry)
    waiting.sort(key=lambda sample: sample["state"] != "ready_to_compare")
    return {"waiting_on_you": waiting, **({"approved_not_started": approved} if include_approved else {})}


def _work_identity(prefix: str, library_types: Mapping[str, str], files: Mapping[str, _Item], name: CatalogName) -> dict[str, Any]:
    if library_types.get(prefix.partition("/")[0]) == "tv":
        return season_identity(prefix)
    if item := files.get(prefix):
        return file_identity(prefix, item.file_name(prefix), item.kind)
    scope = media_scope_from_prefix(prefix, match="descendants", library_types=library_types)
    return file_identity(prefix, scope.display_title(name), scope.domain)


def _work(
        connection: DBClient,
        controller_storage: Mapping[str, Any],
        storage_admits_work: bool,
        computers: list[dict[str, Any]],
        library_types: Mapping[str, str], files: Mapping[str, _Item],
) -> dict[str, Any]:
    name = catalog_media_names(connection, library_types)
    paused = bool(load_queue_state(connection).get("is_paused")) or background_work_is_paused(connection)
    waiting_count = count_pending_encode_work(connection)
    running_count = sum(running_encode_counts_by_host(connection).values())
    stop_reasons = []
    if not storage_admits_work:
        stop_reasons.append("storage_unavailable")
    if waiting_count and not any(computer["state"] in WORKING_COMPUTER_STATES for computer in computers):
        stop_reasons.append("no_computer_ready")
    if paused:
        state = "paused"
    elif stop_reasons:
        state = "stopped"
    elif running_count:
        state = "running"
    else:
        state = "idle"
    return {
        "state": state,
        "paused_by_owner": paused,
        "paused_check_seasons": [_work_identity(folder, library_types, files, name) for folder in paused_check_folders(connection)],
        "stop_reasons": stop_reasons,
        "running_count": running_count,
        "running_seasons": _running_seasons(connection, library_types, files, name),
        "waiting_count": waiting_count,
        "original_check_wait_reasons": original_check_wait_reasons(connection),
        "storage": [
            {"mount_point": mount.get("mount_point"), "status": mount.get("status"), "failure": mount.get("last_failure_kind")}
            for mount in controller_storage.get("mounts") or []
        ],
    }


def _running_seasons(connection: DBClient, library_types: Mapping[str, str], files: Mapping[str, _Item], name: CatalogName) -> list[dict[str, Any]]:
    """The seasons or titles being compressed now, oldest job first, each named once."""
    prefixes = connection.execute(
        select(encode_jobs.c.prefix)
        .where(encode_jobs.c.status == "running")
        .where(encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS))
        .order_by(encode_jobs.c.created_at.asc())
    ).scalars().all()
    return [_work_identity(prefix, library_types, files, name) for prefix in dict.fromkeys(str(prefix) for prefix in prefixes)]


def _computers_whose_window_fits_no_waiting_file(
        connection: DBClient, computers: list[Mapping[str, Any]], *, now: datetime, deadlines: list[datetime] | None = None,
) -> set[str]:
    ready = [dict(row) for row in computers if _computer_state(row) == "ready" and row.get("schedule_closes_at")]
    if not ready:
        return set()
    jobs = list_encode_jobs(
        connection, statuses=("queued",), limit=count_pending_encode_work(connection), job_kinds=RUNNABLE_ENCODE_JOB_KINDS,
    )
    if deadlines is None:
        samples = load_encode_duration_samples(connection)
    else:
        from mediaforce.web.runtime.app_computers import work_duration_samples

        samples = work_duration_samples(connection)
    manifest_items_cache: dict[Path, list[dict[str, Any]] | None] = {}

    def fits_no_job(host: dict[str, Any]) -> bool:
        allowed = [job for job in jobs if _host_allows_library(host, _encode_job_library_key(job))]
        if not allowed:
            return False
        if deadlines is None:
            return not any(fits_window(job, host) for job in allowed)
        fits = [fits_window(job, host) for job in allowed]
        return not any(fits)

    def fits_window(job: dict[str, Any], host: dict[str, Any]) -> bool:
        if job.get("bypass_schedule"):
            return True
        items = _encode_job_estimate_items(job, manifest_items_cache=manifest_items_cache)
        if not items:
            return True
        estimate = estimate_encode_job_duration(items, host, samples)
        fits = estimate_fits_before_schedule_close(estimate, host, now=now)
        if deadlines is not None and fits and (close := parse_schedule_close_deadline(host.get("schedule_closes_at"))):
            deadlines.append(close - timedelta(seconds=estimate.total_seconds) + timedelta(microseconds=1))
        return fits

    return {str(host.get("key")) for host in ready if fits_no_job(host)}


def _computer(row: Mapping[str, Any], *, window_too_short: bool = False) -> dict[str, Any]:
    state = "too_little_time" if window_too_short else _computer_state(row)
    attention_reason = (
        (row.get("recovery") or {}).get("reason")
        if not row.get("available") and (row.get("recovery") or {}).get("status") == "action_required" else None
    )
    return {
        "key": row.get("key"),
        "name": row.get("label"),
        "platform": row.get("platform"),
        "state": state,
        "needs_you": (
            state in {"password_needed", "identity_changed", "new_name", "remote_login_off", "unreachable_long",
                      "recovery_required", "python_missing", "no_address", "controller_media_access"}
            or attention_reason is not None
        ),
        "attention_reason": attention_reason,
        "attention_since": (row.get("recovery") or {}).get("first_failure_at"),
        "running_count": int(row.get("active_encode_count") or 0),
        "schedule_opens_at": row.get("schedule_next_opens_at"),
        "cooldown_until": row.get("cooldown_until"),
    }


def _computer_state(row: Mapping[str, Any]) -> str:
    if is_awaiting_first_check(str(row.get("message") or "")):
        return "checking"
    if not row.get("available"):
        return _unavailable_computer_state(row)
    if int(row.get("active_encode_count") or 0):
        if not row.get("schedule_open") and any(
            not job.get("bypass_schedule") and not job.get("schedule_close_deadline_at")
            for job in row.get("running_jobs") or []
        ):
            return "finishing_file"
        return "busy"
    if "encode_queue" not in {str(capability).lower() for capability in row.get("capabilities") or []}:
        return "not_encoding"
    if row.get("controller_storage_issue"):
        return "storage_unreachable"
    if row.get("active_flag") == "cooldown":
        return "cooling_down"
    if row.get("schedule_profile") == "never":
        return "schedule_disabled"
    if not row.get("schedule_open"):
        return "outside_schedule"
    return "ready" if row.get("queue_active") else "not_ready"


def _unavailable_computer_state(row: Mapping[str, Any]) -> str:
    recovery = row.get("recovery") or {}
    if recovery.get("absence_state"):
        return str(recovery["absence_state"])
    if row.get("check_failure") and row["check_failure"] != "controller_storage_unavailable":
        return str(row["check_failure"])
    if recovery.get("status") == "action_required":
        return "recovery_required"
    if recovery.get("status") == "retrying" and row.get("storage_recovery_available"):
        return "reconnecting"
    if row.get("missing_mounts") or row.get("controller_storage_issue"):
        return "storage_unreachable"
    return str(row.get("check_failure") or "not_ready")


def _events(connection: DBClient, library_types: Mapping[str, str], file_name: Callable[[str], str]) -> list[dict[str, Any]]:
    rows = connection.execute(
        select(
            item_events.c.id,
            item_events.c.event_type,
            item_events.c.created_at,
            library_items.c.media_root,
            library_items.c.rel_path,
            staged_artifacts.c.bytes_saved,
        )
        .select_from(
            item_events.join(library_items, item_events.c.library_item_id == library_items.c.id).outerjoin(
                staged_artifacts, staged_artifacts.c.library_item_id == library_items.c.id
            )
        )
        .where(item_events.c.event_type.in_(EVENT_KINDS))
        .order_by(item_events.c.created_at.desc(), item_events.c.id.desc())
        .limit(EVENT_LIMIT)
    ).mappings()
    return [_event(row, library_types.get(str(row["media_root"]), "other"), file_name(str(row["rel_path"]))) for row in rows]


def _event(row: DBRow, media_type: str, display_name: str) -> dict[str, Any]:
    parts = PurePosixPath(str(row["rel_path"])).parts
    season_prefix = "/".join(parts[:3]) if media_type == "tv" and len(parts) >= 4 else None
    return {
        "media_type": media_type,
        "id": int(row["id"]),
        "kind": row["event_type"],
        "at": row["created_at"],
        "rel_path": row["rel_path"],
        "display_name": display_name,
        "season": season_identity(season_prefix) if season_prefix else None,
        "bytes_saved": int(row["bytes_saved"]) if row["event_type"] == "promotion_completed" and row["bytes_saved"] else None,
    }


def _original_backups(connection: DBClient, promotions: Mapping[int, _Promotion]) -> dict[str, int]:
    removed = confirmed_originals_removed_item_ids(connection) | redo_item_ids(connection)
    waiting = [promotion for item_id, promotion in promotions.items() if promotion.has_backup and item_id not in removed]
    return {"count": len(waiting), "bytes": sum(promotion.source_size_bytes for promotion in waiting)}


def _kept_original(kept: Mapping[int, Mapping[str, Any]], cards: list[Mapping[str, Any]]) -> dict[str, Any]:
    kept_by_season: dict[tuple[str, str], int] = defaultdict(int)
    for row in kept.values():
        kept_by_season[(str(row["prefix"]), str(row["reason_code"]))] += 1
    held = []
    for card in cards:
        state = card.get("page_state") or {}
        reasons = _hold_reason_codes(card.get("lifecycle"))
        if state.get("key") == "motion_held":
            reasons.append("motion_pattern")
        if reasons:
            identity = (file_identity(str(card["prefix"]), str(card["show"]), str(card["media_type"]))
                        if card.get("media_type") else season_identity(str(card["prefix"])))
            held.append({**identity, "reasons": reasons})
    return {
        "kept": [
            {**season_identity(prefix), "reason": f"motion_{reason}", "item_count": count}
            for (prefix, reason), count in sorted(kept_by_season.items())
        ],
        "kept_item_count": len(kept),
        "held": held,
    }


def _hold_reason_codes(lifecycle: Mapping[str, Any] | None) -> list[str]:
    codes: list[str] = []
    for season in (lifecycle or {}).get("seasons") or []:
        for reason in season.get("hold_reasons") or []:
            code = reason.get("code")
            if code and code not in codes:
                codes.append(code)
    return codes
