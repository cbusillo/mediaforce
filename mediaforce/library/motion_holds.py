"""How the queue's motion-pattern gate splits files, read the same way by queueing and by the pages.

`cadence_safety_partition` is the gate itself; `queue_motion_holds` reads it without changing
anything, for pages, library cards and the movie library to count and offer only what queueing takes.

A file the owner chose to keep original (`motion_keep_decisions`) is kept apart from every other
group while its source is the one the choice was made for: queueing, checks and the held-files sweep
leave it alone until the owner undoes the choice or the source changes.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from mediaforce.core.type_defs import object_dict
from mediaforce.core.db import DBClient
from mediaforce.core.db_tables import kept_titles, library_item_evidence_state, library_items, motion_keep_decisions
from mediaforce.encoding.cadence import CADENCE_EVIDENCE_KIND, cadence_awaits_as_is_decision, cadence_policy_snapshot
from mediaforce.library.calculation_reuse import reuse_library_calculation
from mediaforce.library.candidate_selection import CandidateDecision, MotionHolds
from mediaforce.library.evidence_state import EVIDENCE_STATE_ANALYSIS_REQUIRED, \
    EVIDENCE_STATE_CLASSIFICATION_REQUIRED, EVIDENCE_STATE_CURRENT, project_library_item_evidence_state, \
    sync_library_item_evidence_state
from mediaforce.library.item_presence import LIBRARY_ITEM_PRESENT, library_item_is_missing
from mediaforce.library.motion_keep_state import kept_original_item_ids, library_item_source_sql

@dataclass(frozen=True, slots=True)
class CadenceSafetyPartition:
    cleared_item_ids: frozenset[int]
    blocked_item_ids: frozenset[int]
    evidence_required_item_ids: frozenset[int]
    # The evidence-required files a check can be queued for; a folder queue holds these back for it.
    check_needed_item_ids: frozenset[int] = frozenset()
    # Files the owner chose to keep original for their current source; they are in no other group.
    kept_item_ids: frozenset[int] = frozenset()

    @property
    def excluded_item_ids(self) -> frozenset[int]:
        return self.blocked_item_ids | self.evidence_required_item_ids | self.kept_item_ids

    @property
    def queueable_item_ids(self) -> frozenset[int]:
        """What a folder queue takes now: the old folder gate passed files no check can be queued for."""
        return self.cleared_item_ids | (self.evidence_required_item_ids - self.check_needed_item_ids)


# Evidence states a motion-pattern check can be queued for.
_CHECKABLE_STATES = (EVIDENCE_STATE_ANALYSIS_REQUIRED, EVIDENCE_STATE_CLASSIFICATION_REQUIRED)


def cadence_safety_partition(
        connection: DBClient,
        *,
        library_item_ids: Sequence[int],
        synchronize: bool,
) -> CadenceSafetyPartition:
    normalized_ids = sorted({int(item_id) for item_id in library_item_ids if int(item_id) > 0})
    if not normalized_ids:
        return CadenceSafetyPartition(frozenset(), frozenset(), frozenset())
    items = connection.execute(
        select(library_items.c.id, library_items.c.fingerprint, library_items.c.content_version_fingerprint,
               library_items.c.missing_since, library_items.c.cadence_summary_json).where(library_items.c.id.in_(normalized_ids))
    ).mappings().fetchall()
    if synchronize:
        for item in items:
            sync_library_item_evidence_state(
                connection,
                item,
                CADENCE_EVIDENCE_KIND,
            )
    rows = connection.execute(
        select(library_item_evidence_state.c.library_item_id, library_item_evidence_state.c.state, library_item_evidence_state.c.decision_status,
               library_item_evidence_state.c.summary_sha256, library_item_evidence_state.c.source_fingerprint,
               library_item_evidence_state.c.policy_hash).where(
            library_item_evidence_state.c.library_item_id.in_(normalized_ids),
            library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND,
        )
    ).mappings().fetchall()
    state_by_item_id: dict[int, Any] = {
        int(row["library_item_id"]): row
        for row in rows
    }
    if not synchronize:
        # The same projection syncing would store, so a page reads what the synchronized queue decides.
        for item in items:
            item_id = int(item["id"])
            projection = project_library_item_evidence_state(
                item,
                CADENCE_EVIDENCE_KIND,
                previous_state=state_by_item_id.get(item_id),
            )
            state_by_item_id[item_id] = {
                "state": projection.state,
                "decision_status": projection.decision_status,
            }
    present_item_ids = {int(item["id"]) for item in items if not library_item_is_missing(item)}
    kept_item_ids = kept_original_item_ids(connection, items, forget_lapsed=synchronize)
    cleared_item_ids: set[int] = set()
    blocked_item_ids: set[int] = set()
    evidence_required_item_ids: set[int] = set()
    check_needed_item_ids: set[int] = set()
    for item_id in normalized_ids:
        if item_id in kept_item_ids:
            continue
        row = state_by_item_id.get(item_id)
        state = str(row.get("state") or "") if row is not None else ""
        decision_status = str(row.get("decision_status") or "") if row is not None else ""
        if state == EVIDENCE_STATE_CURRENT and decision_status == "resolved":
            cleared_item_ids.add(item_id)
        elif state == EVIDENCE_STATE_CURRENT:
            blocked_item_ids.add(item_id)
        else:
            evidence_required_item_ids.add(item_id)
            if state in _CHECKABLE_STATES and item_id in present_item_ids:
                check_needed_item_ids.add(item_id)
    return CadenceSafetyPartition(
        cleared_item_ids=frozenset(cleared_item_ids),
        blocked_item_ids=frozenset(blocked_item_ids),
        evidence_required_item_ids=frozenset(evidence_required_item_ids),
        check_needed_item_ids=frozenset(check_needed_item_ids),
        kept_item_ids=kept_item_ids,
    )


def queue_motion_holds(connection: DBClient, decisions: Sequence[CandidateDecision]) -> MotionHolds:
    return reuse_library_calculation(
        connection, "motion_holds",
        (select(library_items.c.id, library_items.c.status, library_items.c.missing_since, library_items.c.fingerprint,
                library_items.c.content_version_fingerprint, library_items.c.cadence_summary_json),
         select(library_item_evidence_state).where(library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND),
         select(motion_keep_decisions), kept_titles),
        (tuple(decision.item_id for decision in decisions if decision.workflow_lane == "encode"), cadence_policy_snapshot()),
        lambda: _queue_motion_holds(connection, decisions),
    )


def _queue_motion_holds(connection: DBClient, decisions: Sequence[CandidateDecision]) -> MotionHolds:
    partition = cadence_safety_partition(
        connection,
        library_item_ids=[decision.item_id for decision in decisions if decision.workflow_lane == "encode"],
        synchronize=False,
    )
    return MotionHolds(
        held=partition.blocked_item_ids,
        check_needed=partition.check_needed_item_ids,
        unchecked=partition.evidence_required_item_ids - partition.check_needed_item_ids,
        as_is=frozenset(compressible_motion_files(connection, sorted(partition.blocked_item_ids))),
        kept=partition.kept_item_ids,
    )


def compressible_motion_files(connection: DBClient, item_ids: Sequence[int]) -> dict[int, Mapping[str, Any]]:
    if not item_ids:
        return {}
    previous = {row["library_item_id"]: object_dict(row) for row in connection.execute(
        select(library_item_evidence_state).where(
            library_item_evidence_state.c.library_item_id.in_(item_ids),
            library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND,
        )
    ).mappings()}
    rows = connection.execute(
        select(library_items, motion_keep_decisions.c.reason_code)
        .outerjoin(motion_keep_decisions, (motion_keep_decisions.c.library_item_id == library_items.c.id)
                   & (motion_keep_decisions.c.source_fingerprint == library_item_source_sql()))
        .where(library_items.c.id.in_(item_ids), LIBRARY_ITEM_PRESENT, library_items.c.status != "promoted")
    ).mappings()
    eligible = {}
    for record in rows:
        row = object_dict(record)
        if row["reason_code"] not in (None, "unclear", "partly_interlaced", "mixed") or not row["fingerprint"]:
            continue
        if not cadence_awaits_as_is_decision(cadence_summary_payload(row["cadence_summary_json"])):
            continue
        evidence = project_library_item_evidence_state(row, CADENCE_EVIDENCE_KIND, previous_state=previous.get(row["id"]))
        if evidence.state == EVIDENCE_STATE_CURRENT:
            eligible[int(row["id"])] = row
    return eligible


def cadence_summary_payload(summary_json: Any) -> dict[str, Any]:
    """A stored cadence summary as a dict; empty when it is missing or unreadable."""
    try:
        payload = json.loads(str(summary_json or "{}"))
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}
