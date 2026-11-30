import copy
import json
import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from statistics import median, quantiles
from typing import Any, Literal

from sqlalchemy import select

from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient
from mediaforce.core.db_tables import library_items
from mediaforce.core.evidence import build_evidence_envelope, stable_policy_hash, stable_source_id
from mediaforce.core.type_defs import mapping_dict, object_dict, object_list
from mediaforce.library.candidate_selection import SEASON_PATTERN, encode_candidate_decisions, season_identity
from mediaforce.library.motion_keep_state import title_is_kept
from mediaforce.library.media_scopes import MediaScope, media_scope_from_prefix, resolve_media_scope, scope_rel_path_filter
from mediaforce.library.movie_workflow import classify_movie_path, movie_item_included
from mediaforce.library.planner import build_manifest_item
from mediaforce.library.source_evidence import load_source_evidence, load_source_evidence_context

REPRESENTATIVE_SELECTION_TOOL = "mediaforce.representative_selection"
REPRESENTATIVE_SELECTION_TOOL_VERSION = "1"
REPRESENTATIVE_SELECTION_POLICY_VERSION = 3
MEANINGFUL_CLUSTER_FRACTION = 0.20

_PREFERRED_SAMPLE_STATUSES = frozenset({"discovered", "planned", "validated", "encoded"})
TECHNICAL_PROFILE_DIMENSIONS = ("video_codec", "resolution", "cadence", "audio_layout", "runtime")
FINGERPRINT_DIMENSIONS = (
    "luma",
    "gradient",
    "motion",
    "texture",
    "noise",
    "duplicate_cadence",
    "animation",
    "audio_complexity",
)
_UNKNOWN_PROFILE_VALUE = "unknown"
_SUMMARY_GROUP_LIMIT = 6
_PUBLIC_ITEM_FIELDS = (
    "library_item_id",
    "rel_path",
    "source_size_bytes",
    "video_codec",
    "video_bitrate",
    "width",
    "height",
    "cadence_class",
    "duration_seconds",
    "container",
    "status",
    "recommendation",
    "priority_score",
    "recommendation_reason",
    "audio_summary",
    "subtitle_summary",
    "attachment_summary",
    "resolved_policy",
    "media_fingerprint_decision",
    "original_source_evidence",
    "representative_basis",
)
_OPTIONAL_TECHNICAL_FIELDS = (
    "cadence_class",
    "cadence",
    "frame_cadence_class",
    "frame_rate_class",
)


@dataclass(frozen=True, slots=True)
class RepresentativePopulation:
    basis: Literal["production", "all_items"]
    excluded_count: int = 0
    reason: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "basis": self.basis,
            "excluded_count": self.excluded_count,
            "reason": self.reason,
        }


UNCHECKED_POPULATION = RepresentativePopulation(
    basis="all_items",
    reason="Whether these files are in production was not checked.",
)
_NO_PRODUCTION_FILES_REASON = "No file here is ready for production yet, so the sample is chosen from every file."


@dataclass(slots=True)
class RepresentativeSelection:
    selected_items: tuple[dict[str, Any], ...]
    payload: dict[str, Any]

    def primary_item(self) -> dict[str, Any]:
        item = copy.deepcopy(self.selected_items[0])
        item["representative_source_id"] = self.payload["primary_source_id"]
        item["representative_selection"] = copy.deepcopy(self.payload)
        return item

    def public_payload(self) -> dict[str, Any]:
        return copy.deepcopy(self.payload)


@dataclass(slots=True)
class _Candidate:
    item: dict[str, Any]
    source_id: str
    rel_path: str
    fingerprint: str | None
    duration_seconds: float | None
    size_bytes: int | None
    profile: dict[str, str]

    @property
    def sort_key(self) -> tuple[str, str, str]:
        return self.rel_path.casefold(), self.rel_path, self.source_id


def evidence_sources(items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    sources = [
        {
            "source_id": str(item.get("source_id") or stable_source_id(item)),
            "fingerprint": _source_fingerprint(item),
        }
        for item in items
    ]
    return sorted(sources, key=lambda source: (str(source["source_id"]), str(source.get("fingerprint") or "")))


def public_representative_item(item: Mapping[str, Any]) -> dict[str, Any]:
    payload = {
        field: copy.deepcopy(item[field])
        for field in _PUBLIC_ITEM_FIELDS
        if field in item
    }
    payload["source_id"] = str(item.get("representative_source_id") or stable_source_id(item))
    return payload


def load_representative_selection(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str,
        *,
        now: datetime | None = None,
) -> RepresentativeSelection | None:
    scope, items, population = load_representative_candidates(connection, config, prefix, now=now)
    if not items:
        return None
    return select_representatives(
        items,
        prefix=scope.prefix,
        domain=scope.domain,
        policy=config.resolve_policy(scope.prefix),
        population=population,
    )


def load_representative_candidates(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str,
        *,
        now: datetime | None = None,
) -> tuple[MediaScope, list[dict[str, Any]], RepresentativePopulation]:
    scope, candidate_rows, population = load_representative_population(connection, config, prefix, now=now)
    items: list[dict[str, Any]] = []
    context = load_source_evidence_context(connection) if candidate_rows else None
    for row in candidate_rows:
        row_payload = mapping_dict(row)
        item = build_manifest_item(row_payload, config)
        source = load_source_evidence(connection, int(row["id"]), context=context)
        item["original_source_evidence"] = source.to_reference()
        item["representative_basis"] = "direct-input"
        for field in _OPTIONAL_TECHNICAL_FIELDS:
            if row_payload.get(field) not in (None, ""):
                item[field] = row_payload[field]
        items.append(item)
    return scope, items, population


def load_representative_candidate_rows(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str,
) -> tuple[MediaScope, list[Mapping[str, Any]]]:
    scope, rows, _population = load_representative_population(connection, config, prefix)
    return scope, rows


def load_representative_population(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str,
        *,
        now: datetime | None = None,
) -> tuple[MediaScope, list[Mapping[str, Any]], RepresentativePopulation]:
    """Return the files a sample may come from: those production would encode, else every file."""
    scope, rows = _scope_candidate_rows(connection, config, prefix)
    if not rows:
        return scope, [], RepresentativePopulation(basis="all_items", reason=_NO_PRODUCTION_FILES_REASON)
    eligible_item_ids = _production_eligible_item_ids(connection, config, scope, rows, now=now)
    production_rows = [row for row in rows if int(row["id"]) in eligible_item_ids]
    if not production_rows:
        return scope, rows, RepresentativePopulation(basis="all_items", reason=_NO_PRODUCTION_FILES_REASON)
    return scope, production_rows, RepresentativePopulation(
        basis="production",
        excluded_count=len(rows) - len(production_rows),
    )


def _scope_candidate_rows(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str,
) -> tuple[MediaScope, list[Mapping[str, Any]]]:
    scope = resolve_media_scope(connection, prefix, library_types=config.library_type_map)
    rows = connection.execute(
        select(library_items)
        .where(scope_rel_path_filter(library_items.c.rel_path, scope), ~title_is_kept(library_items.c.rel_path))
        .order_by(library_items.c.rel_path.asc())
    ).mappings().fetchall()
    if not rows:
        return scope, []

    library = config.library_definition_map.get(scope.root, {})
    if str(library.get("type") or "") == "movie":
        policy = library.get("policy") if isinstance(library.get("policy"), dict) else {}
        explicit_exact = scope.match == "exact_item"
        rows = [
            row
            for row in rows
            if (
                membership := classify_movie_path(str(row["rel_path"]), root=scope.root)
            ) is not None
            and movie_item_included(membership, policy, explicit_exact=explicit_exact)[0]
        ]
        if not rows:
            return scope, []

    preferred_rows = [row for row in rows if str(row.get("status") or "") in _PREFERRED_SAMPLE_STATUSES]
    return scope, preferred_rows or list(rows)


def _production_eligible_item_ids(
        connection: DBClient,
        config: MediaforceConfig,
        scope: MediaScope,
        rows: Sequence[Mapping[str, Any]],
        *,
        now: datetime | None,
) -> set[int]:
    decisions = encode_candidate_decisions(
        connection,
        config,
        prefixes=_decision_prefixes(config, scope, rows),
        now=now,
    )
    return {decision.item_id for decision in decisions if decision.eligible}


def _decision_prefixes(
        config: MediaforceConfig,
        scope: MediaScope,
        rows: Sequence[Mapping[str, Any]],
) -> list[str]:
    # A season or episode is judged against its whole show (which season is current), so asking
    # for the show keeps the lookup to that show instead of the whole library.
    if scope.domain != "tv" or scope.kind in {"library_root", "tv_series"}:
        return [scope.prefix]
    series_prefixes = {
        season.series_prefix
        for row in rows
        if (season := season_identity(dict(row), library_types=config.library_type_map)) is not None
    }
    return list(series_prefixes) if len(series_prefixes) == 1 else [scope.prefix]


def select_representatives(
        items: Sequence[Mapping[str, Any]],
        *,
        prefix: str = "",
        domain: str | None = None,
        policy: Mapping[str, Any] | None = None,
        tool_version: str = REPRESENTATIVE_SELECTION_TOOL_VERSION,
        fingerprint_dimensions: Iterable[str] | None = None,
        population: RepresentativePopulation = UNCHECKED_POPULATION,
) -> RepresentativeSelection:
    if not items:
        raise ValueError("At least one representative candidate is required")

    active_fingerprint_dimensions = _normalize_fingerprint_dimensions(fingerprint_dimensions)
    coverage_dimensions = (*TECHNICAL_PROFILE_DIMENSIONS, *active_fingerprint_dimensions)
    item_payloads = [copy.deepcopy(dict(item)) for item in items]
    candidates, median_runtime, median_size = _representative_candidates(item_payloads)
    outlier_reasons = _outlier_reasons(candidates)
    profile_counts = _profile_counts(candidates, coverage_dimensions)
    dominant_profile = {
        dimension: _dominant_value(profile_counts[dimension])
        for dimension in coverage_dimensions
    }
    required_targets, target_counts = _required_coverage_targets(
        candidates,
        outlier_reasons,
        profile_dimensions=coverage_dimensions,
    )

    primary = min(
        candidates,
        key=lambda candidate: _selection_sort_key(
            candidate,
            dominant_profile=dominant_profile,
            median_runtime=median_runtime,
            median_size=median_size,
            outlier_reasons=outlier_reasons,
            profile_dimensions=coverage_dimensions,
        ),
    )
    selected = [primary]
    newly_covered: dict[str, set[tuple[str, str]]] = {
        primary.source_id: required_targets & _profile_targets(primary, coverage_dimensions),
    }
    uncovered_targets = required_targets - _profile_targets(primary, coverage_dimensions)
    while uncovered_targets:
        covering_candidates = [
            candidate
            for candidate in candidates
            if candidate not in selected and uncovered_targets & _profile_targets(candidate, coverage_dimensions)
        ]
        if not covering_candidates:
            break
        next_candidate = min(
            covering_candidates,
            key=lambda candidate: _coverage_sort_key(
                candidate,
                uncovered_targets=uncovered_targets,
                target_counts=target_counts,
                dominant_profile=dominant_profile,
                median_runtime=median_runtime,
                median_size=median_size,
                outlier_reasons=outlier_reasons,
                profile_dimensions=coverage_dimensions,
            ),
        )
        covered = uncovered_targets & _profile_targets(next_candidate, coverage_dimensions)
        selected.append(next_candidate)
        newly_covered[next_candidate.source_id] = covered
        uncovered_targets -= covered

    assignments = _representation_assignments(
        candidates,
        selected,
        profile_dimensions=coverage_dimensions,
    )
    # Only the primary is encoded and reviewed today; the other picks show what else would need a sample.
    measured = [primary]
    measured_source_ids = [candidate.source_id for candidate in measured]
    unmeasured_source_ids = [candidate.source_id for candidate in selected[1:]]
    measured_targets = {
        target
        for candidate in measured
        for target in _profile_targets(candidate, coverage_dimensions)
    }
    coverage = _coverage_payload(
        candidates,
        measured,
        _representation_assignments(candidates, measured, profile_dimensions=coverage_dimensions),
        profile_counts,
        required_targets,
        required_targets - measured_targets,
        outlier_reasons,
        profile_dimensions=coverage_dimensions,
    )
    untested_groups = _untested_groups(candidates, measured)
    coverage["selected_item_count"] = len(selected)
    coverage["untested_groups"] = untested_groups
    confidence = _confidence_payload(coverage)
    domain = domain or media_scope_from_prefix(prefix, match="descendants").domain
    rationale = [
        _selection_rationale(
            candidate,
            role="primary" if index == 0 else "coverage",
            covers=newly_covered[candidate.source_id],
            target_counts=target_counts,
            total_items=len(candidates),
            assignment=assignments[candidate.source_id],
            dominant_profile=dominant_profile,
            outlier_reasons=outlier_reasons,
            profile_dimensions=coverage_dimensions,
        )
        for index, candidate in enumerate(selected)
    ]
    outliers = [
        {
            "source_id": candidate.source_id,
            "rel_path": candidate.rel_path,
            "reasons": outlier_reasons[candidate.source_id],
            "selected": candidate in selected,
        }
        for candidate in candidates
        if candidate.source_id in outlier_reasons
    ]
    selected_items = [
        _selected_item_payload(candidate, rationale[index])
        for index, candidate in enumerate(selected)
    ]
    selection_policy = {
        "version": REPRESENTATIVE_SELECTION_POLICY_VERSION,
        "meaningful_cluster_fraction": MEANINGFUL_CLUSTER_FRACTION,
        "profile_dimensions": list(TECHNICAL_PROFILE_DIMENSIONS),
        "fingerprint_dimensions": list(active_fingerprint_dimensions),
        "numeric_outliers_required_for_coverage": False,
    }
    policy_snapshot = {
        "selection": selection_policy,
        "folder": copy.deepcopy(object_dict(policy)),
        "items": [
            {
                "source_id": candidate.source_id,
                "resolved_policy": copy.deepcopy(object_dict(candidate.item.get("resolved_policy"))),
            }
            for candidate in candidates
        ],
    }
    policy_hash = stable_policy_hash(policy_snapshot)
    evidence_result = {
        "primary_source_id": primary.source_id,
        "selected_source_ids": [candidate.source_id for candidate in selected],
        "measured_source_ids": measured_source_ids,
        "unmeasured_source_ids": unmeasured_source_ids,
        "population": population.to_payload(),
        "rationale": rationale,
        "coverage": coverage,
        "outliers": outliers,
        "confidence": confidence,
        "selection_policy": selection_policy,
    }
    evidence = build_evidence_envelope(
        kind="representative_selection",
        sources=evidence_sources([candidate.item for candidate in candidates]),
        policy_hash=policy_hash,
        tool_name=REPRESENTATIVE_SELECTION_TOOL,
        tool_version=tool_version,
        subject={"prefix": prefix.strip().strip("/")},
        measurement={
            "unit": "items",
            "sample_job_id": None,
            "media_ranges": [
                {
                    "source_id": candidate.source_id,
                    "start_seconds": 0.0,
                    "end_seconds": candidate.duration_seconds,
                }
                for candidate in selected
                if candidate.duration_seconds is not None
            ],
        },
        result=evidence_result,
    )
    payload = {
        "schema_version": REPRESENTATIVE_SELECTION_POLICY_VERSION,
        "selection_id": evidence["evidence_id"],
        "primary_source_id": primary.source_id,
        "selected_items": selected_items,
        "measured_source_ids": measured_source_ids,
        "unmeasured_source_ids": unmeasured_source_ids,
        "population": population.to_payload(),
        "coverage": coverage,
        "coverage_summary": sample_coverage_summary(coverage, is_tv=domain == "tv"),
        "outliers": outliers,
        "confidence": confidence,
        "evidence": evidence,
    }
    return RepresentativeSelection(
        selected_items=tuple(candidate.item for candidate in selected),
        payload=payload,
    )


def representative_profiles(
        items: Sequence[Mapping[str, Any]],
        *,
        fingerprint_dimensions: Iterable[str] | None = None,
) -> dict[str, dict[str, str]]:
    active_fingerprint_dimensions = _normalize_fingerprint_dimensions(fingerprint_dimensions)
    profile_dimensions = (*TECHNICAL_PROFILE_DIMENSIONS, *active_fingerprint_dimensions)
    candidates, _median_runtime, _median_size = _representative_candidates(
        [copy.deepcopy(dict(item)) for item in items]
    )
    return {
        candidate.source_id: {
            dimension: candidate.profile[dimension]
            for dimension in profile_dimensions
        }
        for candidate in candidates
    }


def _representative_candidates(
        item_payloads: Sequence[dict[str, Any]],
) -> tuple[list[_Candidate], float | None, float | None]:
    median_runtime = _median_positive(item.get("duration_seconds") for item in item_payloads)
    median_size = _median_positive(
        item.get("source_size_bytes", item.get("size_bytes"))
        for item in item_payloads
    )
    candidates = sorted(
        (_candidate(item, median_runtime) for item in item_payloads),
        key=lambda candidate: candidate.sort_key,
    )
    return candidates, median_runtime, median_size


def _candidate(item: dict[str, Any], median_runtime: float | None) -> _Candidate:
    duration_seconds = _positive_float(item.get("duration_seconds"))
    size_bytes = _positive_int(item.get("source_size_bytes", item.get("size_bytes")))
    return _Candidate(
        item=item,
        source_id=stable_source_id(item),
        rel_path=_normalized_rel_path(item.get("rel_path")),
        fingerprint=_source_fingerprint(item),
        duration_seconds=duration_seconds,
        size_bytes=size_bytes,
        profile={
            "video_codec": _video_codec_class(item.get("video_codec")),
            "resolution": _resolution_class(item.get("width"), item.get("height")),
            "cadence": _cadence_class(item),
            "audio_layout": _audio_layout_class(item),
            "runtime": _runtime_class(duration_seconds, median_runtime),
            **_fingerprint_profile(item),
        },
    )


def _selection_sort_key(
        candidate: _Candidate,
        *,
        dominant_profile: Mapping[str, str],
        median_runtime: float | None,
        median_size: float | None,
        outlier_reasons: Mapping[str, list[str]],
        profile_dimensions: Sequence[str],
) -> tuple[Any, ...]:
    mismatch_count = sum(
        candidate.profile[dimension] != dominant_profile[dimension]
        for dimension in profile_dimensions
    )
    return (
        len(outlier_reasons.get(candidate.source_id, [])),
        mismatch_count,
        _numeric_distance(candidate.duration_seconds, median_runtime),
        _numeric_distance(candidate.size_bytes, median_size),
        candidate.sort_key,
    )


def _coverage_sort_key(
        candidate: _Candidate,
        *,
        uncovered_targets: set[tuple[str, str]],
        target_counts: Mapping[tuple[str, str], int],
        dominant_profile: Mapping[str, str],
        median_runtime: float | None,
        median_size: float | None,
        outlier_reasons: Mapping[str, list[str]],
        profile_dimensions: Sequence[str],
) -> tuple[Any, ...]:
    covered = uncovered_targets & _profile_targets(candidate, profile_dimensions)
    covered_items = sum(target_counts[target] for target in covered)
    return (
        -covered_items,
        -len(covered),
        *_selection_sort_key(
            candidate,
            dominant_profile=dominant_profile,
            median_runtime=median_runtime,
            median_size=median_size,
            outlier_reasons=outlier_reasons,
            profile_dimensions=profile_dimensions,
        ),
    )


def _representation_assignments(
        candidates: Sequence[_Candidate],
        selected: Sequence[_Candidate],
        *,
        profile_dimensions: Sequence[str],
) -> dict[str, dict[str, Any]]:
    assignments = {
        candidate.source_id: {
            "represented_item_count": 0,
            "represented_runtime_seconds": 0.0,
        }
        for candidate in selected
    }
    for candidate in candidates:
        representative = min(
            selected,
            key=lambda selected_candidate: _representation_distance(
                candidate,
                selected_candidate,
                profile_dimensions=profile_dimensions,
            ),
        )
        assignment = assignments[representative.source_id]
        assignment["represented_item_count"] += 1
        if candidate.duration_seconds is not None:
            assignment["represented_runtime_seconds"] += candidate.duration_seconds
    for assignment in assignments.values():
        assignment["represented_runtime_seconds"] = round(
            float(assignment["represented_runtime_seconds"]),
            3,
        )
    return assignments


def _representation_distance(
        candidate: _Candidate,
        representative: _Candidate,
        *,
        profile_dimensions: Sequence[str],
) -> tuple[Any, ...]:
    profile_mismatches = sum(
        candidate.profile[dimension] != representative.profile[dimension]
        for dimension in profile_dimensions
    )
    return (
        profile_mismatches,
        _numeric_distance(candidate.duration_seconds, representative.duration_seconds),
        _numeric_distance(candidate.size_bytes, representative.size_bytes),
        representative.sort_key,
    )


def _coverage_payload(
        candidates: Sequence[_Candidate],
        measured: Sequence[_Candidate],
        assignments: Mapping[str, Mapping[str, Any]],
        profile_counts: Mapping[str, Counter[str]],
        required_targets: set[tuple[str, str]],
        uncovered_targets: set[tuple[str, str]],
        outlier_reasons: Mapping[str, list[str]],
        *,
        profile_dimensions: Sequence[str],
) -> dict[str, Any]:
    measured_profiles = {
        tuple(candidate.profile[dimension] for dimension in profile_dimensions)
        for candidate in measured
    }
    exact_candidates = [
        candidate
        for candidate in candidates
        if tuple(candidate.profile[dimension] for dimension in profile_dimensions) in measured_profiles
    ]
    total_runtime = sum(candidate.duration_seconds or 0.0 for candidate in candidates)
    exact_runtime = sum(candidate.duration_seconds or 0.0 for candidate in exact_candidates)
    meaningful_covered = len(required_targets - uncovered_targets)
    dimensions: dict[str, Any] = {}
    for dimension in profile_dimensions:
        covered_values = {candidate.profile[dimension] for candidate in measured}
        covered_item_count = sum(
            count
            for value, count in profile_counts[dimension].items()
            if value in covered_values
        )
        dimensions[dimension] = {
            "covered_item_count": covered_item_count,
            "total_item_count": len(candidates),
            "item_fraction": _fraction(covered_item_count, len(candidates)),
            "covered_values": sorted(covered_values),
            "uncovered_values": [
                {
                    "value": value,
                    "item_count": count,
                    "item_fraction": _fraction(count, len(candidates)),
                    "meaningful": (dimension, value) in required_targets,
                }
                for value, count in sorted(profile_counts[dimension].items())
                if value not in covered_values
            ],
        }

    known_facts = sum(
        candidate.profile[dimension] != _UNKNOWN_PROFILE_VALUE
        for candidate in candidates
        for dimension in profile_dimensions
    )
    total_facts = len(candidates) * len(profile_dimensions)
    return {
        "candidate_item_count": len(candidates),
        "candidate_runtime_seconds": round(total_runtime, 3),
        "measured_item_count": len(measured),
        "represented_item_count": sum(
            int(assignment["represented_item_count"])
            for assignment in assignments.values()
        ),
        "represented_runtime_seconds": round(
            sum(float(assignment["represented_runtime_seconds"]) for assignment in assignments.values()),
            3,
        ),
        "exact_profile_item_count": len(exact_candidates),
        "exact_profile_runtime_seconds": round(exact_runtime, 3),
        "exact_profile_item_fraction": _fraction(len(exact_candidates), len(candidates)),
        "meaningful_cluster_count": len(required_targets),
        "covered_meaningful_cluster_count": meaningful_covered,
        "meaningful_cluster_fraction": _fraction(meaningful_covered, len(required_targets)),
        "known_fact_fraction": _fraction(known_facts, total_facts),
        "outlier_item_count": len(outlier_reasons),
        "dimensions": dimensions,
    }


def _confidence_payload(coverage: Mapping[str, Any]) -> dict[str, Any]:
    exact_fraction = float(coverage["exact_profile_item_fraction"])
    meaningful_fraction = float(coverage["meaningful_cluster_fraction"])
    known_fraction = float(coverage["known_fact_fraction"])
    candidate_count = int(coverage["candidate_item_count"])
    outlier_fraction = _fraction(int(coverage["outlier_item_count"]), candidate_count)
    untested_group_count = len(object_list(coverage.get("untested_groups")))
    if (
            meaningful_fraction == 1.0
            and exact_fraction >= 0.80
            and known_fraction >= 0.75
            and outlier_fraction <= 0.10
            and untested_group_count == 0
    ):
        level = "high"
    elif meaningful_fraction == 1.0 and exact_fraction >= 0.60 and known_fraction >= 0.50:
        level = "medium"
    else:
        level = "low"
    return {
        "level": level,
        "known_fact_fraction": known_fraction,
        "exact_profile_item_fraction": exact_fraction,
        "outlier_item_fraction": outlier_fraction,
        "untested_group_count": untested_group_count,
    }


def _untested_groups(
        candidates: Sequence[_Candidate],
        measured: Sequence[_Candidate],
) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for kind, group_key, label in (
            ("season", _season_group, _season_label),
            ("video_format", _video_format_group, _video_format_label),
            ("resolution", _resolution_group, _resolution_label),
    ):
        tested_values = {group_key(candidate) for candidate in measured}
        counts = Counter(
            value
            for candidate in candidates
            if (value := group_key(candidate)) is not None and value not in tested_values
        )
        groups.extend(
            {"kind": kind, "value": value, "label": label(value), "item_count": count}
            for value, count in sorted(counts.items(), key=lambda entry: _group_sort_key(kind, entry[0]))
        )
    return groups


def _season_group(candidate: _Candidate) -> str | None:
    parts = candidate.rel_path.split("/")
    if len(parts) < 4:
        return None
    folder = parts[2]
    if folder.casefold() == "specials":
        return "0"
    match = SEASON_PATTERN.fullmatch(folder)
    return str(int(match.group(1))) if match is not None else None


def _season_label(value: str) -> str:
    return "Specials" if value == "0" else f"Season {value}"


def _video_format_group(candidate: _Candidate) -> str | None:
    codec = candidate.profile["video_codec"]
    return None if codec == _UNKNOWN_PROFILE_VALUE else codec


def _video_format_label(value: str) -> str:
    labels = {"h264": "H.264", "hevc": "HEVC (H.265)", "mpeg2video": "MPEG-2", "vc1": "VC-1"}
    return f"{labels.get(value, value.upper())} video"


def _resolution_group(candidate: _Candidate) -> str | None:
    resolution = candidate.profile["resolution"]
    return None if resolution == _UNKNOWN_PROFILE_VALUE else resolution


def _resolution_label(value: str) -> str:
    return "4K" if value == "2160p" else value


def _group_sort_key(kind: str, value: str) -> tuple[int, str]:
    return (int(value), "") if kind == "season" else (0, value)


def sample_coverage_summary(coverage: Mapping[str, Any], *, is_tv: bool) -> str | None:
    measured_count = coverage.get("measured_item_count")
    total_count = coverage.get("candidate_item_count")
    untested_groups = coverage.get("untested_groups")
    if not isinstance(measured_count, int) or not isinstance(total_count, int) or not isinstance(untested_groups, list):
        return None
    noun = "episode" if is_tv else "file"
    tested = f"Tested {measured_count} of {total_count} {noun}{'' if total_count == 1 else 's'}."
    if measured_count == total_count:
        return tested
    if not untested_groups:
        features = "season, video format and resolution" if is_tv else "video format and resolution"
        return f"{tested} The sample covers every known {features} in this group."
    labels = [str(group["label"]) for group in untested_groups]
    shown = labels[:_SUMMARY_GROUP_LIMIT]
    if len(labels) > len(shown):
        shown.append(f"{len(labels) - len(shown)} more")
    return f"{tested} Not yet tested: {', '.join(shown)}."


def _selection_rationale(
        candidate: _Candidate,
        *,
        role: str,
        covers: set[tuple[str, str]],
        target_counts: Mapping[tuple[str, str], int],
        total_items: int,
        assignment: Mapping[str, Any],
        dominant_profile: Mapping[str, str],
        outlier_reasons: Mapping[str, list[str]],
        profile_dimensions: Sequence[str],
) -> dict[str, Any]:
    covered_clusters = [
        {
            "dimension": dimension,
            "value": value,
            "item_count": target_counts[(dimension, value)],
            "item_fraction": _fraction(target_counts[(dimension, value)], total_items),
        }
        for dimension, value in sorted(covers)
    ]
    dominant_matches = [
        dimension
        for dimension in profile_dimensions
        if candidate.profile[dimension] == dominant_profile[dimension]
    ]
    if role == "primary":
        summary = "Closest non-outlier match to the dominant technical profile and median runtime/source size."
    else:
        labels = ", ".join(f"{cluster['dimension']}={cluster['value']}" for cluster in covered_clusters)
        summary = f"Adds meaningful folder coverage for {labels}."
    if candidate.source_id in outlier_reasons:
        summary = f"{summary} Selected despite a numeric outlier because its technical coverage is required."
    return {
        "source_id": candidate.source_id,
        "role": role,
        "summary": summary,
        "dominant_matches": dominant_matches,
        "covers": covered_clusters,
        "represented_item_count": int(assignment["represented_item_count"]),
        "represented_runtime_seconds": float(assignment["represented_runtime_seconds"]),
    }


def _selected_item_payload(candidate: _Candidate, rationale: Mapping[str, Any]) -> dict[str, Any]:
    public_item = public_representative_item(candidate.item)
    public_item.update(
        {
            "source_id": candidate.source_id,
            "technical_profile": dict(candidate.profile),
            "rationale": copy.deepcopy(dict(rationale)),
        }
    )
    return public_item


def _required_coverage_targets(
        candidates: Sequence[_Candidate],
        outlier_reasons: Mapping[str, list[str]],
        *,
        profile_dimensions: Sequence[str],
) -> tuple[set[tuple[str, str]], dict[tuple[str, str], int]]:
    threshold = max(1, math.ceil(len(candidates) * MEANINGFUL_CLUSTER_FRACTION))
    targets: set[tuple[str, str]] = set()
    target_counts: dict[tuple[str, str], int] = {}
    for dimension in profile_dimensions:
        eligible_candidates = [
            candidate
            for candidate in candidates
            if not (
                dimension == "runtime"
                and any(reason.startswith("runtime_") for reason in outlier_reasons.get(candidate.source_id, []))
            )
        ]
        counts = Counter(candidate.profile[dimension] for candidate in eligible_candidates)
        for value, count in counts.items():
            if value == _UNKNOWN_PROFILE_VALUE or count < threshold:
                continue
            target = (dimension, value)
            targets.add(target)
            target_counts[target] = count
    return targets, target_counts


def _profile_targets(candidate: _Candidate, profile_dimensions: Sequence[str]) -> set[tuple[str, str]]:
    return {
        (dimension, candidate.profile[dimension])
        for dimension in profile_dimensions
        if candidate.profile[dimension] != _UNKNOWN_PROFILE_VALUE
    }


def _profile_counts(
        candidates: Sequence[_Candidate],
        profile_dimensions: Sequence[str],
) -> dict[str, Counter[str]]:
    return {
        dimension: Counter(candidate.profile[dimension] for candidate in candidates)
        for dimension in profile_dimensions
    }


def _dominant_value(counts: Counter[str]) -> str:
    known_counts = {
        value: count
        for value, count in counts.items()
        if value != _UNKNOWN_PROFILE_VALUE
    }
    candidates = known_counts or dict(counts)
    return min(candidates, key=lambda value: (-candidates[value], value))


def _outlier_reasons(candidates: Sequence[_Candidate]) -> dict[str, list[str]]:
    reasons: dict[str, list[str]] = {}
    for source_id in _numeric_outlier_ids(candidates, "duration_seconds"):
        reasons.setdefault(source_id, []).append("runtime_outlier")
    for source_id in _numeric_outlier_ids(candidates, "size_bytes"):
        reasons.setdefault(source_id, []).append("source_size_outlier")
    return reasons


def _numeric_outlier_ids(candidates: Sequence[_Candidate], attribute: str) -> set[str]:
    values = [
        float(value)
        for candidate in candidates
        if (value := getattr(candidate, attribute)) is not None
    ]
    if len(values) < 4:
        return set()
    first_quartile, _, third_quartile = quantiles(values, n=4, method="inclusive")
    interquartile_range = third_quartile - first_quartile
    if interquartile_range > 0:
        lower_bound = first_quartile - 1.5 * interquartile_range
        upper_bound = third_quartile + 1.5 * interquartile_range
    else:
        middle = float(median(values))
        lower_bound = middle * 0.5
        upper_bound = middle * 2.0
    return {
        candidate.source_id
        for candidate in candidates
        if (value := getattr(candidate, attribute)) is not None
        and (float(value) < lower_bound or float(value) > upper_bound)
    }


def _median_positive(values: Iterable[object]) -> float | None:
    positive_values = [value for raw_value in values if (value := _positive_float(raw_value)) is not None]
    if not positive_values:
        return None
    return float(median(positive_values))


def _numeric_distance(value: int | float | None, reference: int | float | None) -> float:
    if value is None or reference is None or value <= 0 or reference <= 0:
        return math.inf
    return abs(math.log(float(value) / float(reference)))


def _video_codec_class(value: object) -> str:
    codec = str(value or "").strip().lower().replace("_", "-")
    aliases = {
        "avc": "h264",
        "avc1": "h264",
        "h.264": "h264",
        "h265": "hevc",
        "h.265": "hevc",
        "x265": "hevc",
    }
    return aliases.get(codec, codec or _UNKNOWN_PROFILE_VALUE)


def _resolution_class(width: object, height: object) -> str:
    width_value = _positive_int(width)
    height_value = _positive_int(height)
    if width_value is None or height_value is None:
        return _UNKNOWN_PROFILE_VALUE
    largest_dimension = max(width_value, height_value)
    if largest_dimension >= 3800:
        return "2160p"
    if largest_dimension >= 2500:
        return "1440p"
    if largest_dimension >= 1900:
        return "1080p"
    if largest_dimension >= 1200:
        return "720p"
    return f"{width_value}x{height_value}"


def _cadence_class(item: Mapping[str, Any]) -> str:
    cadence = item.get("cadence_class") or item.get("frame_cadence_class") or item.get("frame_rate_class")
    cadence_payload = object_dict(item.get("cadence"))
    cadence = cadence or cadence_payload.get("classification") or cadence_payload.get("class") or cadence_payload.get("kind")
    normalized = str(cadence or "").strip().lower().replace("-", "_").replace(" ", "_")
    return normalized or _UNKNOWN_PROFILE_VALUE


def _audio_layout_class(item: Mapping[str, Any]) -> str:
    explicit_layout = str(item.get("audio_layout") or "").strip().lower()
    if explicit_layout:
        return explicit_layout
    tracks = item.get("audio_summary")
    if isinstance(tracks, str):
        try:
            tracks = json.loads(tracks)
        except json.JSONDecodeError:
            tracks = []
    channels = sorted(
        {
            channel_count
            for track in object_list(tracks)
            if isinstance(track, Mapping)
            and (channel_count := _positive_int(track.get("channels"))) is not None
        }
    )
    if not channels:
        return _UNKNOWN_PROFILE_VALUE
    labels = {
        1: "mono",
        2: "stereo",
        6: "5.1",
        8: "7.1",
    }
    return "+".join(labels.get(channel_count, f"{channel_count}ch") for channel_count in channels)


def _fingerprint_profile(item: Mapping[str, Any]) -> dict[str, str]:
    decision = object_dict(item.get("media_fingerprint_decision"))
    if not decision or str(decision.get("status") or "") != "measured":
        return {dimension: _UNKNOWN_PROFILE_VALUE for dimension in FINGERPRINT_DIMENSIONS}
    traits = {str(value) for value in object_list(decision.get("traits"))}
    finding_ids = {
        str(finding.get("id"))
        for finding in (object_dict(value) for value in object_list(decision.get("findings")))
    }
    values = traits | finding_ids
    return {
        "luma": "dark" if "dark_luma" in values else "typical",
        "gradient": "gradient_risk" if "dark_gradient_banding_risk" in values else "typical",
        "motion": "high_motion" if "high_motion" in values else "typical",
        "texture": "high_texture" if "high_texture" in values else "typical",
        "noise": _noise_profile(values),
        "duplicate_cadence": "duplicate_cadence" if "duplicate_cadence" in values else "typical",
        "animation": "animation_cues" if "animation_cues" in values else "typical",
        "audio_complexity": "complex" if "audio_complexity" in values else "typical",
    }


def _normalize_fingerprint_dimensions(dimensions: Iterable[str] | None) -> tuple[str, ...]:
    if dimensions is None:
        return FINGERPRINT_DIMENSIONS
    requested_dimensions = {str(dimension).strip() for dimension in dimensions}
    unsupported_dimensions = sorted(requested_dimensions - set(FINGERPRINT_DIMENSIONS))
    if unsupported_dimensions:
        labels = ", ".join(unsupported_dimensions)
        raise ValueError(f"Unsupported fingerprint dimensions: {labels}")
    return tuple(dimension for dimension in FINGERPRINT_DIMENSIONS if dimension in requested_dimensions)


def _noise_profile(values: set[str]) -> str:
    for value in (
            "likely_film_grain",
            "likely_analog_noise",
            "compression_noise_advisory",
            "uncertain_noise_mix",
    ):
        if value in values:
            return value
    return "typical"


def _runtime_class(duration_seconds: float | None, median_runtime: float | None) -> str:
    if duration_seconds is None or median_runtime is None or median_runtime <= 0:
        return _UNKNOWN_PROFILE_VALUE
    ratio = duration_seconds / median_runtime
    if ratio < 0.75:
        return "short"
    if ratio > 1.25:
        return "long"
    return "typical"


def _source_fingerprint(item: Mapping[str, Any]) -> str | None:
    value = item.get("source_fingerprint", item.get("fingerprint"))
    fingerprint = str(value or "").strip()
    return fingerprint or None


def _normalized_rel_path(value: object) -> str:
    return str(value or "").strip().strip("/").replace("\\", "/")


def _positive_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        parsed = float(value)
    except ValueError:
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def _positive_int(value: object) -> int | None:
    parsed = _positive_float(value)
    return int(parsed) if parsed is not None else None


def _fraction(numerator: int | float, denominator: int | float) -> float:
    if denominator <= 0:
        return 1.0
    return round(float(numerator) / float(denominator), 4)
