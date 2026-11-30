import re
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from sqlalchemy import or_, outerjoin, select

from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient
from mediaforce.core.db_tables import library_items, plex_item_metadata, series_metadata, staged_artifacts
from mediaforce.core.type_defs import object_dict
from mediaforce.library.item_presence import LIBRARY_ITEM_PRESENT
from mediaforce.library.calculation_reuse import reuse_library_calculation
from mediaforce.library.library_settings import normalize_library_policy, normalize_library_type
from mediaforce.library.media_scopes import (
    MediaScope,
    normalize_scope_prefix,
    path_matches_scope,
    resolve_media_scopes,
    scope_rel_path_filter,
)
from mediaforce.library.movie_workflow import classify_movie_path, movie_item_included
from mediaforce.library.other_profiles import (
    OTHER_FOLDER_SCOPE_MAX_ITEMS,
    other_group_scope_for_rel_path,
    other_item_profile_blocker,
)
from mediaforce.library.planner import build_manifest_item
from mediaforce.library.workflow_state import ENCODE_CANDIDATE_STATUSES, PREFIX_QUERY_BATCH_SIZE, EncodeEligibility, derive_item_workflow_state, rel_path_in_scopes
from mediaforce.tuning.stream_budget import (
    StreamBudgetLedger,
    StreamBudgetProjectionBlocker,
    stream_budget_projection_blocker,
)

LifecycleMode = Literal["auto", "on", "off"]
ProviderState = Literal["active", "ended", "unknown", "stale"]
SEASON_PATTERN = re.compile(r"^Season\s+0*(\d+)$", re.IGNORECASE)
OVERRIDEABLE_HOLD_CODES = frozenset({"recent_acquisition", "current_season"})


@dataclass(frozen=True, slots=True)
class SeasonIdentity:
    series_prefix: str
    season_prefix: str
    season_number: int | None
    label: str
    is_special: bool
    ambiguous: bool = False


@dataclass(frozen=True, slots=True)
class AgeEvidence:
    timestamp: datetime | None
    source: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp.isoformat(timespec="seconds") if self.timestamp is not None else None,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class HoldReason:
    code: str
    label: str
    detail: str
    release_at: datetime | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "detail": self.detail,
            "release_at": self.release_at.isoformat(timespec="seconds") if self.release_at is not None else None,
        }


@dataclass(frozen=True, slots=True)
class CandidateDecision:
    row: dict[str, Any]
    workflow_lane: str
    season: SeasonIdentity | None
    policy_mode: LifecycleMode
    provider_state: ProviderState
    provider_status: str | None
    provider_observed_at: datetime | None
    is_current_season: bool
    age: AgeEvidence
    season_rank_age: AgeEvidence
    season_activity_at: datetime | None
    hold_reasons: tuple[HoldReason, ...]
    manual_override: bool
    media_role: str | None
    production_included: bool
    production_blocker: str | None
    profile_blocker: str | None
    target_size_blocker: StreamBudgetProjectionBlocker | None
    ranking_mode: str
    media_domain: str

    @property
    def item_id(self) -> int:
        return int(self.row["item_id"])

    @property
    def eligible(self) -> bool:
        return (
            self.workflow_lane == "encode"
            and self.production_included
            and self.target_size_blocker is None
            and (not self.hold_reasons or self.override_applied)
        )

    @property
    def override_applied(self) -> bool:
        return self.manual_override and all(reason.code in OVERRIDEABLE_HOLD_CODES for reason in self.hold_reasons)

    def provenance(self, *, rank_position: int | None = None) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "eligible": self.eligible,
            "workflow_lane": self.workflow_lane,
            "policy_mode": self.policy_mode,
            "provider_state": self.provider_state,
            "provider_status": self.provider_status,
            "provider_observed_at": (
                self.provider_observed_at.isoformat(timespec="seconds")
                if self.provider_observed_at is not None
                else None
            ),
            "series_prefix": self.season.series_prefix if self.season is not None else None,
            "season_prefix": self.season.season_prefix if self.season is not None else None,
            "season_number": self.season.season_number if self.season is not None else None,
            "is_current_season": self.is_current_season,
            "hold_reasons": [reason.to_payload() for reason in self.hold_reasons],
            "manual_override": self.manual_override,
            "override_applied": self.override_applied,
            "media_role": self.media_role,
            "production_included": self.production_included,
            "production_blocker": self.production_blocker,
            "profile_blocker": self.profile_blocker,
            "target_size_blocker": (
                self.target_size_blocker.to_payload()
                if self.target_size_blocker is not None
                else None
            ),
            "ranking_mode": self.ranking_mode,
            "media_domain": self.media_domain,
            "media_age": self.age.to_payload(),
            "season_rank_age": self.season_rank_age.to_payload(),
            "season_activity_at": (
                self.season_activity_at.isoformat(timespec="seconds")
                if self.season_activity_at is not None
                else None
            ),
            "rank_position": rank_position,
        }


@dataclass(frozen=True, slots=True)
class OlderSeasonOverrideSelection:
    series_prefix: str
    latest_season_number: int | None
    latest_season_prefixes: tuple[str, ...]
    included_season_prefixes: tuple[str, ...]
    overridden_season_prefixes: tuple[str, ...]
    candidate_count: int
    overridden_candidate_count: int
    current_size_bytes: int

    @property
    def available(self) -> bool:
        return bool(self.included_season_prefixes) and self.candidate_count > 0

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "mode": "older_seasons",
            "available": self.available,
            "series_prefix": self.series_prefix,
            "latest_season_number": self.latest_season_number,
            "latest_season_label": (
                f"Season {self.latest_season_number}"
                if self.latest_season_number is not None
                else None
            ),
            "latest_season_prefixes": list(self.latest_season_prefixes),
            "included_season_prefixes": list(self.included_season_prefixes),
            "overridden_season_prefixes": list(self.overridden_season_prefixes),
            "season_count": len(self.included_season_prefixes),
            "candidate_count": self.candidate_count,
            "overridden_candidate_count": self.overridden_candidate_count,
            "already_eligible_candidate_count": (
                self.candidate_count - self.overridden_candidate_count
            ),
            "current_size_bytes": self.current_size_bytes,
        }


def _candidate_query_prefix(scope: MediaScope) -> str | None:
    """The rows a scope's decisions depend on: its own, or its whole show for a TV season or episode."""
    if scope.domain in {"other", "movie"} or scope.kind in {"library_root", "tv_series"}:
        return scope.prefix
    parts = PurePosixPath(scope.prefix).parts
    return "/".join(parts[:2]) if len(parts) >= 2 else None


def project_candidates(
        connection: DBClient,
        config: MediaforceConfig,
        *,
        prefixes: list[str] | None = None,
        statuses: set[str] | frozenset[str] | None = None,
        now: datetime | None = None,
        manual_override_prefix: str | None = None,
        manual_override_prefixes: Collection[str] | None = None,
) -> list[CandidateDecision]:
    current_time = (now or datetime.now(tz=UTC)).astimezone(UTC)
    plans = reuse_library_calculation(
        connection, "candidate_plans", (library_items, staged_artifacts, plex_item_metadata, series_metadata),
        (config.raw, config.paths, prefixes, statuses, manual_override_prefix, manual_override_prefixes),
        lambda: _prepare_candidates(connection, config, prefixes=prefixes, statuses=statuses,
                                    manual_override_prefix=manual_override_prefix, manual_override_prefixes=manual_override_prefixes),
        copy_result=list.copy,
    )
    decisions = []
    current_by_season: dict[SeasonIdentity | str, tuple[ProviderState, str | None, datetime | None, tuple[HoldReason, ...]]] = {}
    for plan in plans:
        decision = plan.decision
        key = decision.season if decision.season is not None else str(decision.row["rel_path"])
        if key not in current_by_season:
            provider, status, observed = _provider_state(plan.metadata, now=current_time, stale_after=timedelta(days=plan.stale_days))
            reasons = _hold_reasons(
                season=decision.season, policy_enabled=plan.policy_enabled, mode=decision.policy_mode, provider_state=provider,
                is_current=decision.is_current_season, activity_at=decision.season_activity_at, arrival_at=plan.arrival_at,
                now=current_time, acquisition_days=plan.acquisition_days, inactive_days=plan.inactive_days,
            )
            current_by_season[key] = provider, status, observed, reasons
        provider, status, observed, reasons = current_by_season[key]
        decisions.append(replace(decision, row=dict(decision.row), provider_state=provider, provider_status=status, provider_observed_at=observed, hold_reasons=reasons))
    return decisions


@dataclass(frozen=True, slots=True)
class _CandidatePlan:
    decision: CandidateDecision
    metadata: dict[str, Any]
    policy_enabled: bool
    acquisition_days: int
    inactive_days: int
    stale_days: int
    arrival_at: datetime | None


def _prepare_candidates(
        connection: DBClient,
        config: MediaforceConfig,
        *,
        prefixes: list[str] | None = None,
        statuses: set[str] | frozenset[str] | None = None,
        manual_override_prefix: str | None = None,
        manual_override_prefixes: Collection[str] | None = None,
) -> list[_CandidatePlan]:
    library_types = config.library_type_map
    library_definitions = config.library_definition_map
    resolved_scopes = resolve_media_scopes(
        connection,
        prefixes or [],
        library_types=library_types,
    )
    # A TV season or episode needs its whole show loaded to know which season is current; a movie,
    # an Other group, or a whole show needs only its own rows. Only a whole TV library loads everything.
    query_prefixes = [_candidate_query_prefix(scope) for scope in resolved_scopes]
    query_scopes = (
        resolve_media_scopes(
            connection,
            sorted({prefix for prefix in query_prefixes if prefix is not None}),
            library_types=library_types,
        )
        if resolved_scopes and None not in query_prefixes
        else []
    )
    rows = _load_rows(connection, scopes=query_scopes)
    season_by_item: dict[int, SeasonIdentity | None] = {}
    season_rows: dict[str, list[dict[str, Any]]] = {}
    numbered_by_series: dict[str, set[int]] = {}
    for row in rows:
        item_id = int(row["item_id"])
        season = season_identity(row, library_types=library_types)
        season_by_item[item_id] = season
        if season is None:
            continue
        season_rows.setdefault(season.season_prefix, []).append(row)
        if season.season_number is not None:
            numbered_by_series.setdefault(season.series_prefix, set()).add(season.season_number)

    metadata_by_series = (
        {
            str(row["series_prefix"]): object_dict(row)
            for row in connection.execute(select(series_metadata)).mappings().fetchall()
        }
        if season_rows
        else {}
    )

    season_activity = {
        season_prefix: _latest_timestamp(_content_activity_at(row) for row in grouped_rows)
        for season_prefix, grouped_rows in season_rows.items()
    }
    season_arrival = {
        season_prefix: _latest_timestamp(_media_age(row).timestamp for row in grouped_rows)
        for season_prefix, grouped_rows in season_rows.items()
    }
    season_rank_age = {
        season_prefix: _newest_age_evidence(_media_age(row) for row in grouped_rows)
        for season_prefix, grouped_rows in season_rows.items()
    }
    explicit_scope_keys = {(scope.prefix, scope.match) for scope in resolved_scopes}
    other_rows_by_prefix: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        media_root = str(row.get("media_root") or "")
        library = library_definitions.get(media_root, {})
        if normalize_library_type(library.get("type"), key=media_root) != "other":
            continue
        group_scope = other_group_scope_for_rel_path(str(row.get("rel_path") or ""), config)
        if group_scope is not None:
            other_rows_by_prefix[group_scope.prefix].append(row)
    other_group_blockers: dict[str, str | None] = {}
    for group_prefix, grouped_rows in other_rows_by_prefix.items():
        library = library_definitions.get(str(grouped_rows[0].get("media_root") or ""), {})
        profile_blockers = [
            blocker
            for row in grouped_rows
            if (blocker := other_item_profile_blocker(row, library)) is not None
        ]
        if len(grouped_rows) > OTHER_FOLDER_SCOPE_MAX_ITEMS:
            other_group_blockers[group_prefix] = (
                f"This Other folder contains more than {OTHER_FOLDER_SCOPE_MAX_ITEMS} files. "
                "Split it or use exact-file grouping before processing."
            )
        else:
            other_group_blockers[group_prefix] = profile_blockers[0] if profile_blockers else None
    normalized_overrides = {
        normalize_scope_prefix(prefix)
        for prefix in (manual_override_prefixes or ())
        if normalize_scope_prefix(prefix)
    }
    normalized_override = normalize_scope_prefix(manual_override_prefix or "")
    if normalized_override:
        normalized_overrides.add(normalized_override)
    plans: list[_CandidatePlan] = []
    production_roots = set(config.source_root_map)
    scan_roots = set(config.scan_source_root_map)
    library_context_by_root: dict[str, tuple[dict[str, Any], str, dict[str, Any]]] = {}
    policy_by_prefix: dict[str, dict[str, Any]] = {}

    for row in rows:
        media_root = str(row["media_root"] or "")
        if media_root not in scan_roots:
            continue
        if statuses is not None and str(row["status"] or "") not in statuses:
            continue
        rel_path = str(row["rel_path"] or "")
        if resolved_scopes and not any(scope.includes(rel_path) for scope in resolved_scopes):
            continue
        workflow_lane = derive_item_workflow_state(row).lane
        season = season_by_item[int(row["item_id"])]
        library_context = library_context_by_root.get(media_root)
        if library_context is None:
            library = library_definitions.get(media_root, {})
            library_type = normalize_library_type(library.get("type"), key=media_root)
            library_policy = normalize_library_policy(library_type, library.get("policy"))
            library_context = library, library_type, library_policy
            library_context_by_root[media_root] = library_context
        library, library_type, library_policy = library_context
        membership = (
            classify_movie_path(rel_path, root=media_root)
            if library_type == "movie"
            else None
        )
        explicit_exact = any(
            scope.match == "exact_item" and scope.prefix == rel_path
            for scope in resolved_scopes
        )
        member_included, member_blocker = (
            movie_item_included(membership, library_policy, explicit_exact=explicit_exact)
            if membership is not None
            else (True, None)
        )
        profile_blocker = None
        if library_type == "other":
            group_scope = other_group_scope_for_rel_path(rel_path, config)
            if group_scope is None or (group_scope.prefix, group_scope.match) not in explicit_scope_keys:
                profile_blocker = (
                    "Open this item through its bounded Other Library work unit before processing."
                )
            else:
                profile_blocker = other_group_blockers.get(group_scope.prefix)
        production_enabled = media_root in production_roots
        production_included = production_enabled and member_included and profile_blocker is None
        production_blocker = profile_blocker or member_blocker
        if not production_enabled:
            label = str(library.get("label") or media_root or "This library")
            production_blocker = f"{label} is browse only; set its availability to Production before processing."
        target_size_blocker = (
            _target_size_projection_blocker(row, config)
            if library_type == "movie" and workflow_lane == "encode" and production_included
            else None
        )
        ranking_mode = (
            str(library_policy.get("ranking") or "oldest_added_first")
            if library_type == "movie"
            else "oldest_added_first"
        )
        policy_prefix = season.series_prefix if season is not None else rel_path
        policy = policy_by_prefix.get(policy_prefix)
        if policy is None:
            policy = _resolved_policy(config, policy_prefix)
            policy_by_prefix[policy_prefix] = policy
        lifecycle_keys = (
            "series_lifecycle_mode",
            "season_acquisition_hold_days",
            "current_season_inactive_days",
            "series_metadata_stale_days",
        )
        policy_enabled = season is not None and (
            all(
                isinstance(config.raw.get(section), dict)
                for section in ("video", "audio", "subtitle", "planning")
            )
            or any(key in policy for key in lifecycle_keys)
        )
        mode = _lifecycle_mode(policy.get("series_lifecycle_mode")) if season is not None else "off"
        acquisition_days = _duration_days(policy.get("season_acquisition_hold_days"), 30)
        inactive_days = _duration_days(policy.get("current_season_inactive_days"), 365)
        stale_days = _positive_int(policy.get("series_metadata_stale_days"), 7)
        series_metadata_row = metadata_by_series.get(season.series_prefix, {}) if season is not None else {}
        highest_number = (
            max(numbered_by_series.get(season.series_prefix, set()), default=None)
            if season is not None
            else None
        )
        is_current = (
            season is not None
            and season.season_number is not None
            and season.season_number == highest_number
        )
        activity_at = season_activity.get(season.season_prefix) if season is not None else None
        arrival_at = season_arrival.get(season.season_prefix) if season is not None else None
        rank_age = season_rank_age.get(season.season_prefix, _media_age(row)) if season is not None else _media_age(row)
        manual_override = bool(
            normalized_overrides
            and season is not None
            and season.season_prefix in normalized_overrides
        )
        decision = CandidateDecision(
                row=row,
                workflow_lane=workflow_lane,
                season=season,
                policy_mode=mode,
                provider_state="unknown",
                provider_status=None,
                provider_observed_at=None,
                is_current_season=is_current,
                age=_media_age(row),
                season_rank_age=rank_age,
                season_activity_at=activity_at,
                hold_reasons=(),
                manual_override=manual_override,
                media_role=membership.role if membership is not None else None,
                production_included=production_included,
                production_blocker=production_blocker,
                profile_blocker=profile_blocker,
                target_size_blocker=target_size_blocker,
                ranking_mode=ranking_mode,
                media_domain=library_type,
            )
        plans.append(_CandidatePlan(decision, series_metadata_row, policy_enabled, acquisition_days, inactive_days, stale_days, arrival_at))
    return plans


def encode_candidate_decisions(
        connection: DBClient,
        config: MediaforceConfig,
        *,
        prefixes: list[str],
        now: datetime | None = None,
        manual_override_prefix: str | None = None,
        manual_override_prefixes: Collection[str] | None = None,
) -> list[CandidateDecision]:
    return project_candidates(
        connection,
        config,
        prefixes=prefixes,
        statuses=ENCODE_CANDIDATE_STATUSES,
        now=now,
        manual_override_prefix=manual_override_prefix,
        manual_override_prefixes=manual_override_prefixes,
    )


def older_season_override_selection(
        decisions: list[CandidateDecision],
        series_prefix: str,
) -> OlderSeasonOverrideSelection:
    normalized_series = normalize_scope_prefix(series_prefix)
    scoped = [
        decision
        for decision in decisions
        if decision.season is not None
        and decision.season.series_prefix == normalized_series
    ]
    prefixes_by_number: dict[int, set[str]] = defaultdict(set)
    for decision in scoped:
        season = decision.season
        if season is None or season.season_number is None or season.season_number <= 0:
            continue
        prefixes_by_number[season.season_number].add(season.season_prefix)
    latest_season_number = max(prefixes_by_number, default=None)
    if latest_season_number is None:
        return OlderSeasonOverrideSelection(
            series_prefix=normalized_series,
            latest_season_number=None,
            latest_season_prefixes=(),
            included_season_prefixes=(),
            overridden_season_prefixes=(),
            candidate_count=0,
            overridden_candidate_count=0,
            current_size_bytes=0,
        )

    candidates_by_prefix: dict[str, list[CandidateDecision]] = defaultdict(list)
    season_number_by_prefix: dict[str, int] = {}
    for decision in scoped:
        season = decision.season
        if (
            season is None
            or season.season_number is None
            or season.season_number <= 0
            or decision.workflow_lane != "encode"
        ):
            continue
        candidates_by_prefix[season.season_prefix].append(decision)
        season_number_by_prefix[season.season_prefix] = season.season_number

    duplicate_numbers = {
        season_number
        for season_number, prefixes in prefixes_by_number.items()
        if len(prefixes) > 1
    }
    included: list[str] = []
    overridden: list[str] = []
    candidate_count = 0
    overridden_candidate_count = 0
    current_size_bytes = 0
    for season_prefix, season_decisions in sorted(
            candidates_by_prefix.items(),
            key=lambda item: (season_number_by_prefix[item[0]], item[0]),
    ):
        season_number = season_number_by_prefix[season_prefix]
        if season_number >= latest_season_number or season_number in duplicate_numbers:
            continue
        if any(
            decision.season is None
            or decision.season.ambiguous
            or decision.season.is_special
            or decision.season.season_number != season_number
            or not decision.production_included
            or decision.profile_blocker is not None
            or decision.target_size_blocker is not None
            for decision in season_decisions
        ):
            continue
        if any(
            any(reason.code not in OVERRIDEABLE_HOLD_CODES for reason in decision.hold_reasons)
            for decision in season_decisions
        ):
            continue
        included.append(season_prefix)
        held_count = sum(bool(decision.hold_reasons) for decision in season_decisions)
        if held_count:
            overridden.append(season_prefix)
            overridden_candidate_count += held_count
        candidate_count += len(season_decisions)
        current_size_bytes += sum(
            max(0, int(decision.row.get("size_bytes") or 0))
            for decision in season_decisions
        )

    return OlderSeasonOverrideSelection(
        series_prefix=normalized_series,
        latest_season_number=latest_season_number,
        latest_season_prefixes=tuple(sorted(prefixes_by_number[latest_season_number])),
        included_season_prefixes=tuple(included),
        overridden_season_prefixes=tuple(overridden),
        candidate_count=candidate_count,
        overridden_candidate_count=overridden_candidate_count,
        current_size_bytes=current_size_bytes,
    )


def older_season_candidate_item_ids(
        decisions: list[CandidateDecision],
        selection: OlderSeasonOverrideSelection,
) -> tuple[int, ...]:
    included_prefixes = set(selection.included_season_prefixes)
    return tuple(sorted(
        decision.item_id
        for decision in decisions
        if decision.workflow_lane == "encode"
        and decision.season is not None
        and decision.season.season_prefix in included_prefixes
    ))


def restrict_older_season_override_selection(
        decisions: list[CandidateDecision],
        selection: OlderSeasonOverrideSelection,
        *,
        included_item_ids: Collection[int],
) -> OlderSeasonOverrideSelection:
    included_prefixes = set(selection.included_season_prefixes)
    candidate_decisions = [
        decision
        for decision in decisions
        if decision.workflow_lane == "encode"
        and decision.season is not None
        and decision.season.season_prefix in included_prefixes
    ]
    included_ids = {int(item_id) for item_id in included_item_ids}
    cleared_decisions = [
        decision
        for decision in candidate_decisions
        if decision.item_id in included_ids
    ]
    cleared_prefixes = {
        decision.season.season_prefix
        for decision in cleared_decisions
        if decision.season is not None
    }
    return OlderSeasonOverrideSelection(
        series_prefix=selection.series_prefix,
        latest_season_number=selection.latest_season_number,
        latest_season_prefixes=selection.latest_season_prefixes,
        included_season_prefixes=tuple(
            prefix
            for prefix in selection.included_season_prefixes
            if prefix in cleared_prefixes
        ),
        overridden_season_prefixes=tuple(
            prefix
            for prefix in selection.overridden_season_prefixes
            if prefix in cleared_prefixes
        ),
        candidate_count=len(cleared_decisions),
        overridden_candidate_count=sum(bool(decision.hold_reasons) for decision in cleared_decisions),
        current_size_bytes=sum(
            max(0, int(decision.row.get("size_bytes") or 0))
            for decision in cleared_decisions
        ),
    )


@dataclass(frozen=True, slots=True)
class TargetSizeBlockedFile:
    item_id: int
    rel_path: str
    blocker: StreamBudgetProjectionBlocker


def scope_target_size_partition(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str,
) -> tuple[list[TargetSizeBlockedFile], bool]:
    """Encode candidates whose size goal cannot fit, by path, and whether any candidate is left to try."""
    decisions = [
        decision
        for decision in encode_candidate_decisions(connection, config, prefixes=[prefix])
        if decision.workflow_lane == "encode"
    ]
    blocked = sorted(
        (
            TargetSizeBlockedFile(decision.item_id, str(decision.row.get("rel_path") or ""), decision.target_size_blocker)
            for decision in decisions
            if decision.target_size_blocker is not None
        ),
        key=lambda file: file.rel_path,
    )
    return blocked, len(blocked) < len(decisions)


def scope_target_size_blocker(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str,
) -> StreamBudgetProjectionBlocker | None:
    """The first size-goal blocker, only when it leaves no candidate in the scope to try."""
    blocked, any_left = scope_target_size_partition(connection, config, prefix)
    if not blocked or any_left:
        return None
    return blocked[0].blocker


@dataclass(frozen=True, slots=True)
class MotionHolds:
    """How the queue's motion-pattern gate splits a scope's encode candidates, protected ones included.

    ``held`` have a measured pattern Mediaforce cannot convert on its own and stay original;
    ``as_is`` are the held files the show's one encode-as-is decision could accept. ``check_needed``
    wait for a motion-pattern check, which queueing starts. ``unchecked`` need evidence no check can
    be queued for: a folder queue still takes them, an older-seasons queue does not. ``kept`` are the
    files the owner chose to keep original; they are in no other group and are no longer work. A
    lifecycle override never lifts any of these.
    """

    held: frozenset[int] = frozenset()
    check_needed: frozenset[int] = frozenset()
    unchecked: frozenset[int] = frozenset()
    as_is: frozenset[int] = frozenset()
    kept: frozenset[int] = frozenset()

    def queueable(self, decision: CandidateDecision) -> bool:
        return decision.eligible and decision.item_id not in self.held | self.check_needed | self.kept

    def strictly_cleared(self, item_ids: Collection[int]) -> frozenset[int]:
        """The files whose motion pattern is measured and resolved, as an older-seasons queue requires."""
        return frozenset(item_ids) - self.held - self.check_needed - self.unchecked - self.kept


NO_MOTION_HOLDS = MotionHolds()


# Why a folder queue leaves out a held file, and why its page lists it as staying original.
MOTION_HELD_DETAIL = "Stays original: Mediaforce can't convert its motion pattern safely."
# Why a page lists a file the owner chose to keep original for its motion pattern.
MOTION_KEPT_DETAIL = "Kept original: you chose this for its motion pattern."


def workflow_eligibility(
        decisions: list[CandidateDecision],
        motion_holds: MotionHolds = NO_MOTION_HOLDS,
) -> dict[int, EncodeEligibility]:
    eligibility = {
        decision.item_id: EncodeEligibility(
            eligible=decision.eligible if decision.workflow_lane == "encode" else decision.production_included,
            blocker=(
                decision.production_blocker
                or (decision.target_size_blocker.message if decision.target_size_blocker is not None else None)
                or (decision.hold_reasons[0].detail if decision.hold_reasons else None)
            ),
            blocked=decision.profile_blocker is not None or decision.target_size_blocker is not None,
        )
        for decision in decisions
    }
    # A file waiting for a check stays a candidate, since queueing starts its check and holds it to join after.
    for decision in decisions:
        if decision.eligible and decision.item_id in motion_holds.held:
            eligibility[decision.item_id] = EncodeEligibility(
                eligible=False, blocker=MOTION_HELD_DETAIL, motion_held=True,
            )
        # A kept file is settled whatever else holds it, so it no longer counts as work.
        elif decision.workflow_lane == "encode" and decision.item_id in motion_holds.kept:
            eligibility[decision.item_id] = EncodeEligibility(
                eligible=False, blocker=MOTION_KEPT_DETAIL, kept_original=True,
            )
    return eligibility


def _target_size_projection_blocker(
        row: dict[str, Any],
        config: MediaforceConfig,
) -> StreamBudgetProjectionBlocker | None:
    item = build_manifest_item(row, config)
    ledger = StreamBudgetLedger.from_payload(object_dict(item.get("stream_budget_ledger")))
    return stream_budget_projection_blocker(ledger)


def scope_lifecycle_payload(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str,
        *,
        now: datetime | None = None,
) -> dict[str, Any]:
    normalized_prefix = prefix.strip().strip("/")
    decisions = encode_candidate_decisions(connection, config, prefixes=[normalized_prefix], now=now)
    return scope_lifecycle_payload_from_decisions(normalized_prefix, decisions)


def scope_lifecycle_payload_from_decisions(
        prefix: str,
        decisions: list[CandidateDecision],
        motion_holds: MotionHolds = NO_MOTION_HOLDS,
) -> dict[str, Any]:
    normalized_prefix = prefix.strip().strip("/")
    decisions = [
        decision
        for decision in decisions
        if path_matches_scope(str(decision.row["rel_path"] or ""), normalized_prefix)
    ]
    if not decisions:
        return {
            "schema_version": 1,
            "prefix": normalized_prefix,
            "candidate_count": 0,
            "eligible_candidate_count": 0,
            "eligible_size_bytes": 0,
            "held_candidate_count": 0,
            **_motion_hold_counts([], motion_holds),
            "seasons": [],
        }
    # A file the owner kept original is settled, so no lifecycle hold or override counts it.
    held = [
        decision
        for decision in decisions
        if decision.workflow_lane == "encode" and not decision.eligible and decision.item_id not in motion_holds.kept
    ]
    # What queueing the scope takes now: the motion-pattern gate leaves out the rest of the eligible files.
    eligible = [decision for decision in decisions if motion_holds.queueable(decision)]
    season_groups: dict[str, list[CandidateDecision]] = {}
    for decision in decisions:
        if decision.season is not None:
            season_groups.setdefault(decision.season.season_prefix, []).append(decision)
    seasons = [_season_payload(group, motion_holds) for group in season_groups.values()]
    seasons.sort(key=lambda value: (value.get("season_number") is None, value.get("season_number") or 0, value["prefix"]))
    representative = next((decision for decision in decisions if decision.season is not None), decisions[0])
    reason_counts = Counter(reason.code for decision in held for reason in decision.hold_reasons)
    selected_season_scope = any(
        decision.season is not None
        and (
            decision.season.season_prefix == normalized_prefix
            or normalize_scope_prefix(str(decision.row["rel_path"] or "")) == normalized_prefix
        )
        for decision in decisions
    )
    rank_age = min(
        (decision.season_rank_age.timestamp for decision in eligible if decision.season_rank_age.timestamp is not None),
        default=None,
    )
    return {
        "schema_version": 1,
        "prefix": normalized_prefix,
        "series_prefix": representative.season.series_prefix if representative.season is not None else None,
        "policy_mode": representative.policy_mode,
        "provider_state": representative.provider_state,
        "provider_status": representative.provider_status,
        "provider_observed_at": (
            representative.provider_observed_at.isoformat(timespec="seconds")
            if representative.provider_observed_at is not None
            else None
        ),
        "current_season_number": next(
            (decision.season.season_number for decision in decisions if decision.is_current_season and decision.season),
            None,
        ),
        "candidate_count": sum(decision.workflow_lane == "encode" for decision in decisions),
        "eligible_candidate_count": len(eligible),
        # What queueing the scope selects, so a page can say what it will make without counting published files.
        "eligible_size_bytes": sum(int(decision.row.get("size_bytes") or 0) for decision in eligible),
        "held_candidate_count": len(held),
        **_motion_hold_counts(decisions, motion_holds),
        "hold_reason_counts": dict(reason_counts),
        "ranking_added_at": rank_age.isoformat(timespec="seconds") if rank_age is not None else None,
        # An override lifts only lifecycle timing holds, so it has nothing to take when every protected
        # file is held for its motion pattern too.
        "can_override_holds": bool(
            held
            and selected_season_scope
            and all(all(reason.code in OVERRIDEABLE_HOLD_CODES for reason in decision.hold_reasons) for decision in held)
            and any(decision.item_id not in motion_holds.held for decision in held)
        ),
        "seasons": seasons,
        "older_seasons": (
            older_season_motion_payload(decisions, normalized_prefix, motion_holds)
            if representative.season is not None and representative.season.series_prefix == normalized_prefix
            else None
        ),
    }


def older_season_motion_payload(
        decisions: list[CandidateDecision],
        series_prefix: str,
        motion_holds: MotionHolds,
) -> dict[str, Any]:
    """The show's older-seasons selection narrowed to files whose motion pattern is resolved, as its queue does.

    The counts say how many files stay original for their motion pattern and how many wait for a
    motion-pattern check, which the older-seasons queue starts and holds them for.
    """
    selection = older_season_override_selection(decisions, series_prefix)
    candidate_ids = frozenset(older_season_candidate_item_ids(decisions, selection))
    cleared = restrict_older_season_override_selection(
        decisions, selection, included_item_ids=motion_holds.strictly_cleared(candidate_ids),
    )
    return {
        **cleared.to_payload(),
        "schema_version": 2,
        "cadence_blocked_candidate_count": len(candidate_ids & motion_holds.held),
        "cadence_evidence_required_candidate_count": len(
            candidate_ids & (motion_holds.check_needed | motion_holds.unchecked)
        ),
        "cadence_check_candidate_count": len(candidate_ids & motion_holds.check_needed),
    }


def season_identity(
        row: dict[str, Any],
        *,
        library_types: Mapping[str, str] | None = None,
) -> SeasonIdentity | None:
    rel_path = str(row.get("rel_path") or "")
    parts = Path(rel_path).parts
    if len(parts) < 3:
        return None
    root = parts[0]
    if library_types is None:
        is_tv = root.lower() == "tv"
    else:
        is_tv = normalize_library_type(library_types.get(root), key=root) == "tv"
    if not is_tv:
        return None
    label = parts[2]
    match = SEASON_PATTERN.fullmatch(label)
    path_number = int(match.group(1)) if match is not None else None
    plex_number = _positive_or_zero_int(row.get("plex_season_index"))
    is_special = label.lower() == "specials" or path_number == 0 or plex_number == 0
    if is_special:
        number = None
        ambiguous = False
    else:
        positive_path = path_number if path_number is not None and path_number > 0 else None
        positive_plex = plex_number if plex_number is not None and plex_number > 0 else None
        ambiguous = positive_path is not None and positive_plex is not None and positive_path != positive_plex
        number = None if ambiguous else positive_plex or positive_path
    return SeasonIdentity(
        series_prefix="/".join(parts[:2]),
        season_prefix="/".join(parts[:3]),
        season_number=number,
        label=label,
        is_special=is_special,
        ambiguous=ambiguous,
    )


def candidate_rank_key(decision: CandidateDecision, *, recommendation_score: float, size_bytes: int) -> tuple[Any, ...]:
    timestamp = decision.season_rank_age.timestamp
    if decision.ranking_mode == "largest_first":
        return (
            -size_bytes,
            timestamp is None,
            timestamp or datetime.max.replace(tzinfo=UTC),
            -recommendation_score,
            str(decision.row["rel_path"]),
            decision.item_id,
        )
    return (
        timestamp is None,
        timestamp or datetime.max.replace(tzinfo=UTC),
        -recommendation_score,
        -size_bytes,
        str(decision.season.season_prefix if decision.season is not None else decision.row["rel_path"]),
        str(decision.row["rel_path"]),
        decision.item_id,
    )


def _load_rows(
        connection: DBClient,
        *,
        scopes: list[MediaScope] | None = None,
) -> list[dict[str, Any]]:
    joined = outerjoin(
        outerjoin(
            library_items,
            staged_artifacts,
            staged_artifacts.c.library_item_id == library_items.c.id,
        ),
        plex_item_metadata,
        plex_item_metadata.c.library_item_id == library_items.c.id,
    )
    query = (
        select(
            library_items,
            library_items.c.id.label("item_id"),
            staged_artifacts.c.staging_size_bytes,
            staged_artifacts.c.staging_path,
            staged_artifacts.c.library_item_id.label("staged_library_item_id"),
            staged_artifacts.c.promoted_at,
            staged_artifacts.c.validated_at,
            staged_artifacts.c.quality_metric,
            staged_artifacts.c.quality_score,
            staged_artifacts.c.validation_json,
            plex_item_metadata.c.plex_item_rating_key,
            plex_item_metadata.c.plex_show_rating_key,
            plex_item_metadata.c.plex_season_index,
            plex_item_metadata.c.plex_added_at,
            plex_item_metadata.c.observed_at.label("plex_observed_at"),
        )
        .select_from(joined)
        .where(LIBRARY_ITEM_PRESENT)
    )
    if scopes and len(scopes) > PREFIX_QUERY_BATCH_SIZE:
        matches = rel_path_in_scopes(scopes)
        roots = {scope.root for scope in scopes}
        if "" not in roots:
            query = query.where(library_items.c.media_root.in_(roots))
        return [object_dict(row) for row in connection.execute(query).mappings() if matches(row["rel_path"])]
    if scopes:
        query = query.where(
            or_(*(scope_rel_path_filter(library_items.c.rel_path, scope) for scope in scopes))
        )
    return [object_dict(row) for row in connection.execute(query).mappings().fetchall()]


def _hold_reasons(
        *,
        season: SeasonIdentity | None,
        policy_enabled: bool,
        mode: LifecycleMode,
        provider_state: ProviderState,
        is_current: bool,
        activity_at: datetime | None,
        arrival_at: datetime | None,
        now: datetime,
        acquisition_days: int,
        inactive_days: int,
) -> tuple[HoldReason, ...]:
    if season is None or not policy_enabled:
        return ()
    reasons: list[HoldReason] = []
    if season.ambiguous:
        reasons.append(
            HoldReason(
                code="season_identity_conflict",
                label="Season mismatch",
                detail="The folder name and Plex metadata identify different season numbers.",
            )
        )
    if activity_at is None:
        reasons.append(
            HoldReason(
                code="content_age_unknown",
                label="Age unknown",
                detail="Mediaforce cannot verify when this season was added or replaced.",
            )
        )
        return tuple(reasons)
    acquisition_release = activity_at + timedelta(days=acquisition_days)
    if now < acquisition_release:
        reasons.append(
            HoldReason(
                code="recent_acquisition",
                label="Recent acquisition",
                detail=f"This whole season is held for {acquisition_days} days after its newest addition or replacement.",
                release_at=acquisition_release,
            )
        )
    # A replaced file is not a new episode: only arrivals say the season is still being released.
    inactivity_release = (arrival_at or activity_at) + timedelta(days=inactive_days)
    protection_enabled = mode == "on" or (mode == "auto" and provider_state in {"active", "unknown", "stale"})
    if is_current and protection_enabled and now < inactivity_release:
        reasons.append(
            HoldReason(
                code="current_season",
                label="Current season",
                detail=(
                    "This is the highest numbered season. It releases when a newer season appears "
                    f"or after {inactive_days} days without new episodes."
                ),
                release_at=inactivity_release,
            )
        )
    return tuple(reasons)


def _provider_state(
        row: dict[str, Any],
        *,
        now: datetime,
        stale_after: timedelta,
) -> tuple[ProviderState, str | None, datetime | None]:
    status = str(row.get("tmdb_status") or "").strip() or None
    observed_at = _parse_timestamp(row.get("tmdb_observed_at"))
    if observed_at is None:
        return "unknown", status, None
    verdict = _provider_verdict(status, row.get("tmdb_in_production"))
    # An ended verdict does not expire. A revival shows up as a new season or new episodes, which hold on their own.
    if verdict != "ended" and now - observed_at > stale_after:
        return "stale", status, observed_at
    return verdict, status, observed_at


def _provider_verdict(status: str | None, in_production: object) -> ProviderState:
    if in_production in {1, True}:
        return "active"
    normalized = str(status or "").strip().lower()
    if normalized in {"returning series", "planned", "in production", "pilot"}:
        return "active"
    if normalized in {"ended", "canceled", "cancelled"} or in_production in {0, False}:
        return "ended"
    return "unknown"


def _media_age(row: dict[str, Any]) -> AgeEvidence:
    plex_added_at = _parse_timestamp(row.get("plex_added_at"))
    if plex_added_at is not None:
        return AgeEvidence(plex_added_at, "plex")
    discovered_at = _parse_timestamp(row.get("discovered_at"))
    if discovered_at is not None:
        return AgeEvidence(discovered_at, "mediaforce_discovered")
    mtime_ns = _non_negative_int(row.get("mtime_ns"))
    if mtime_ns is not None and mtime_ns > 0:
        try:
            return AgeEvidence(datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=UTC), "filesystem_mtime")
        except (OSError, OverflowError, ValueError):
            pass
    return AgeEvidence(None, "unknown")


def _content_activity_at(row: dict[str, Any]) -> datetime | None:
    plex_added_at = _parse_timestamp(row.get("plex_added_at"))
    discovered_at = _parse_timestamp(row.get("discovered_at"))
    changed_at = _parse_timestamp(row.get("content_version_changed_at"))
    if plex_added_at is None:
        return _latest_timestamp((changed_at, discovered_at))
    # Plex knows when the file arrived, so Mediaforce first seeing it later is not activity; a later replacement is.
    replaced_at = changed_at if changed_at is not None and (discovered_at is None or changed_at > discovered_at) else None
    # Once Mediaforce publishes its compressed copy, a change recorded at or before that publish is the publish
    # itself or concerns a file that copy replaced; only a later change is new content.
    promoted_at = _parse_timestamp(row.get("promoted_at"))
    if replaced_at is not None and promoted_at is not None and replaced_at <= promoted_at:
        replaced_at = None
    return _latest_timestamp((plex_added_at, replaced_at))


def _newest_age_evidence(values: Any) -> AgeEvidence:
    known = [value for value in values if value.timestamp is not None]
    if not known:
        return AgeEvidence(None, "unknown")
    return max(known, key=lambda value: value.timestamp or datetime.min.replace(tzinfo=UTC))


def _motion_hold_counts(decisions: list[CandidateDecision], motion_holds: MotionHolds) -> dict[str, int]:
    """The motion-pattern split of the files queueing takes normally and of the protected ones an override adds."""
    eligible_ids = {decision.item_id for decision in decisions if decision.eligible}
    protected_ids = {
        decision.item_id for decision in decisions if decision.workflow_lane == "encode" and not decision.eligible
    }
    return {
        "motion_held_candidate_count": len(eligible_ids & motion_holds.held),
        "motion_check_candidate_count": len(eligible_ids & motion_holds.check_needed),
        "protected_motion_held_candidate_count": len(protected_ids & motion_holds.held),
        "protected_motion_check_candidate_count": len(protected_ids & motion_holds.check_needed),
        "motion_as_is_candidate_count": len((eligible_ids | protected_ids) & motion_holds.as_is),
        # Files the owner chose to keep original; they are no longer work.
        "motion_kept_candidate_count": len((eligible_ids | protected_ids) & motion_holds.kept),
        # What an older-seasons queue would take, which requires a resolved motion pattern.
        "motion_cleared_candidate_count": len(motion_holds.strictly_cleared(eligible_ids | protected_ids)),
        "protected_motion_cleared_candidate_count": len(motion_holds.strictly_cleared(protected_ids)),
    }


def _season_payload(decisions: list[CandidateDecision], motion_holds: MotionHolds) -> dict[str, Any]:
    representative = decisions[0]
    # A file the owner kept original is settled, so no lifecycle hold or override counts it.
    held = [
        decision
        for decision in decisions
        if decision.workflow_lane == "encode" and not decision.eligible and decision.item_id not in motion_holds.kept
    ]
    eligible = [decision for decision in decisions if motion_holds.queueable(decision)]
    reasons = []
    seen_codes: set[str] = set()
    for decision in held:
        for reason in decision.hold_reasons:
            if reason.code in seen_codes:
                continue
            seen_codes.add(reason.code)
            reasons.append(reason.to_payload())
    return {
        "prefix": representative.season.season_prefix if representative.season is not None else "",
        "label": representative.season.label if representative.season is not None else "",
        "season_number": representative.season.season_number if representative.season is not None else None,
        "is_special": bool(representative.season and representative.season.is_special),
        "ambiguous": bool(representative.season and representative.season.ambiguous),
        "is_current_season": representative.is_current_season,
        "candidate_count": sum(decision.workflow_lane == "encode" for decision in decisions),
        "eligible_candidate_count": len(eligible),
        "held_candidate_count": len(held),
        **_motion_hold_counts(decisions, motion_holds),
        "hold_reasons": reasons,
        "activity_at": (
            representative.season_activity_at.isoformat(timespec="seconds")
            if representative.season_activity_at is not None
            else None
        ),
        "ranking_added_at": (
            representative.season_rank_age.timestamp.isoformat(timespec="seconds")
            if representative.season_rank_age.timestamp is not None
            else None
        ),
        "ranking_added_source": representative.season_rank_age.source,
    }


def _resolved_policy(config: MediaforceConfig, prefix: str) -> dict[str, Any]:
    try:
        policy = config.resolve_policy(prefix)
    except KeyError:
        planning = config.raw.get("planning")
        return dict(planning) if isinstance(planning, dict) else {}
    planning = policy.get("planning")
    return dict(planning) if isinstance(planning, dict) else {}


def _lifecycle_mode(value: object) -> LifecycleMode:
    normalized = str(value or "auto").strip().lower()
    if normalized in {"auto", "on", "off"}:
        return normalized  # type: ignore[return-value]
    return "auto"


def _latest_timestamp(values: Any) -> datetime | None:
    known = [value for value in values if isinstance(value, datetime)]
    return max(known) if known else None


def _parse_timestamp(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _positive_int(value: object, default: int) -> int:
    parsed = _non_negative_int(value)
    return parsed if parsed is not None and parsed > 0 else default


def _duration_days(value: object, default: int) -> int:
    parsed = _non_negative_int(value)
    return parsed if parsed is not None else default


def _positive_or_zero_int(value: object) -> int | None:
    return _non_negative_int(value)


def _non_negative_int(value: object) -> int | None:
    try:
        parsed = int(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None
