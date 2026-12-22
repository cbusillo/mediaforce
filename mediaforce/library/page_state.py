from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal, get_args

from pathlib import PurePosixPath

from sqlalchemy import select

from mediaforce.core.db_tables import calibration_jobs, library_items
from mediaforce.library.item_presence import LIBRARY_ITEM_PRESENT
from mediaforce.library.media_identity import file_identity
from mediaforce.library.media_scopes import catalog_media_names, media_scope_from_prefix
from mediaforce.library.motion_keep_state import kept_original_clause
from mediaforce.library.workflow_state import build_folder_workflow_states_for_scopes
from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient
from mediaforce.core.type_defs import object_dict, object_list
from mediaforce.encoding.encode_queue import list_child_encode_jobs, load_encode_job
from mediaforce.encoding.plain_failure import no_reachable_quality_setting, plain_failure_summary
from mediaforce.encoding.quality import CONTAINMENT_UNPROVEN_FAILURE_KIND
from mediaforce.tuning.calibration_jobs import load_latest_job, load_latest_jobs_for_prefixes
from mediaforce.tuning.quality_risk import build_quality_risk_contract
from mediaforce.tuning.target_size_search import NO_QUALITY_SAFE_CANDIDATE
from mediaforce.encoding.encode_runtime import OWNER_CHILD_STATUSES, size_exception_question, unfinished_child_reason
from mediaforce.tuning.folder_state import failed_sample_comparison
from mediaforce.encoding.folder_actions import quality_risk_blocks_production
from mediaforce.library.content_kinds import look_group
from mediaforce.tuning.folder_tuning_advice import review_gate
from mediaforce.ops.job_runtime import retryable_saved_sample_job, sample_target_size_failure
from mediaforce.library.workflow_state import SETTLED_ITEM_STATES, all_held_for_motion
from mediaforce.tuning.production_approval import EffectiveApproval, LoadCalibrationState, \
    SampleWait, cached_calibration_loader, effective_production_approval, offered_library_types, sample_wait, \
    season_prefix_of

PageStateKey = Literal[
    "view_only", "cannot_start", "needs_file_choice", "extras_only", "movie_requested", "no_work",
    "needs_test",
    "waiting_for_kind",
    "waiting_for_measurement",
    "sample_waiting",
    "making_test",
    "ready_to_compare",
    "ready_to_make",
    "motion_held",
    "making_season",
    "ready_to_check",
    "finish_blocked",
    "ready_to_finish",
    "finished",
    "needs_help",
]
PageTone = Literal["quiet", "active", "ready", "success", "attention"]
RecoveryKind = Literal["test", "season", "files"]
PageAction = Literal[
    "make_sample",
    "retry_sample",
    "choose_size",
    "review_sample",
    "queue_encode",
    "retry_encode",
    "review_files",
    "validate_outputs",
    "promote_outputs",
    "decide_motion",
    "check_computer",
]
# What a stopped run recorded, most urgent first: the first one found is the one a season shows.
RecordedStopReason = Literal[
    "containment_unproven",
    "unknown",
    "storage_io",
    "controller_storage_unavailable",
    "controller_media_access",
    "host_unavailable",
    "ssh_transport",
    "host_configuration",
    "host_scratch",
    "stale_lease",
    "worker_restart",
    "remote_quality_timeout",
    "controller_database_busy",
    "unreadable_output",
    "output_not_visible",
    "target_size_needs_review",
]
FailureKind = RecordedStopReason | Literal[
    "arithmetic_infeasible",
    "bound_exhausted",
    "quality_conflict",
    "no_quality_safe_candidate",
    "sample_budget_unusable",
    "missing_clips",
    "restarted",
    "no_access",
    "size_under_target",
    "size_over_target",
    "size_unverified",
    "goal_too_small",
    "stopped",
    "unexplained",
    "other",
]
LoadAdviceState = Callable[[MediaforceConfig, str], dict[str, Any] | None]

SAMPLE_RUNNING_STATUSES = frozenset({"starting", "running", "stopping"})
SAMPLE_WAITING_STATUSES = frozenset({"queued", "retry_backoff"})
SAMPLE_FAILED_STATUSES = frozenset({"failed", "stopped", "needs_attention"})
# A size goal that cannot be met stops the same way on every retry; the owner chooses another size.
SIZE_GOAL_FAILURES: frozenset[FailureKind] = frozenset({"arithmetic_infeasible", "bound_exhausted", "quality_conflict"})
_RECORDED_STOP_REASONS: tuple[RecordedStopReason, ...] = get_args(RecordedStopReason)
_SAMPLE_TARGET_FAILURES: dict[str, FailureKind] = {
    "infeasible": "arithmetic_infeasible",
    "bound_exhausted": "bound_exhausted",
    "quality_conflict": "quality_conflict",
}
_ENCODE_QUALITY_FLOOR_REASONS = ("target_band_violates_quality_floor", "target_requires_crossing_quality_floor")


@dataclass(frozen=True, slots=True)
class SourceJob:
    """The job or sample that decided a page state."""

    id: str
    kind: Literal["sample", "encode"]
    prefix: str
    status: str

    def to_payload(self) -> dict[str, str]:
        return {"id": self.id, "kind": self.kind, "prefix": self.prefix, "status": self.status}


@dataclass(frozen=True, slots=True)
class PageState:
    key: PageStateKey
    tone: PageTone
    recovery_kind: RecoveryKind | None = None
    primary_action: PageAction | None = None
    failure: FailureKind | None = None
    source_job: SourceJob | None = None
    # Which approval governs the folder: its own or a parent folder's ("folder"), or its kind of content's ("kind").
    approval_source: str | None = None
    approval_kind: str | None = None
    needs_you: bool = False
    wait_detail: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "tone": self.tone,
            "recovery_kind": self.recovery_kind,
            "primary_action": self.primary_action,
            "failure": self.failure,
            "source_job": self.source_job.to_payload() if self.source_job is not None else None,
            "approval_source": self.approval_source,
            "approval_kind": self.approval_kind,
            "needs_you": self.needs_you,
            "wait_detail": self.wait_detail,
        }


@dataclass(frozen=True, slots=True)
class PageStateFacts:
    """What a page state is decided from, all read from the database and saved samples."""

    prefix: str
    # The folder's workflow state payload, after the status payload's shared-storage check.
    workflow: Mapping[str, Any] | None
    # The encode run the workflow lane came from (its ``source_job_id``).
    encode_job: Mapping[str, Any] | None = None
    # The parts of a stopped folder run: each one's own reason, not the one its row copied.
    encode_children: Sequence[Mapping[str, Any]] = ()
    # The newest sample job at exactly this folder.
    sample_job: Mapping[str, Any] | None = None
    # The saved sample at exactly this folder.
    calibration: Mapping[str, Any] | None = None
    # The approval governing this folder, from the nearest folder holding one.
    approval: EffectiveApproval | None = None
    approval_review_blocked: bool = False
    failed_comparison_ready: bool = False
    sample_wait: SampleWait | None = None
    # The staged-file summary, when the caller read one.
    staged_integrity: Mapping[str, Any] | None = None
    # The scope's lifecycle payload with its motion-pattern counts, for a TV scope.
    lifecycle: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class PageStateSources:
    load_calibration_state: LoadCalibrationState
    load_advice_state: LoadAdviceState


def decide_page_state(facts: PageStateFacts) -> PageState:
    state = _decide_page_state(facts)
    if state.primary_action == "choose_size" and state.recovery_kind == "season" and not _review_availability(facts.calibration, None)[0]:
        state = replace(state, primary_action="review_files")
    needs_you = _needs_you(state, facts)
    state = replace(state, needs_you=needs_you, primary_action=(
        "review_files" if state.key == "making_season" and needs_you else state.primary_action))
    approval = facts.approval
    if approval is None:
        return state
    return replace(state, approval_source=approval.source, approval_kind=approval.kind)


def _needs_you(state: PageState, facts: PageStateFacts) -> bool:
    if state.key == "view_only":
        return False
    workflow = object_dict(facts.workflow)
    return (
        state.key in {"ready_to_compare", "needs_help", "cannot_start", "needs_file_choice", "extras_only"}
        or state.primary_action == "decide_motion"
        or (state.key == "making_season" and bool(workflow.get("needs_owner")))
        or int(object_dict(workflow.get("counts")).get("publish_stopped") or 0) > 0
    )


def _decide_page_state(facts: PageStateFacts) -> PageState:
    workflow = object_dict(facts.workflow)
    lane = str(workflow.get("primary_lane") or "none")
    encode_job = object_dict(facts.encode_job)
    sample_job = object_dict(facts.sample_job)
    calibration = object_dict(facts.calibration) if facts.calibration is not None else None
    sample_status = sample_review_status(sample_job, calibration)
    wait = facts.sample_wait if not facts.approval_review_blocked else None
    follows_kind = wait.kind if wait is not None else None
    if wait and sample_status not in SAMPLE_RUNNING_STATUSES | SAMPLE_WAITING_STATUSES:
        sample_job, sample_status, calibration = {}, "", None

    if workflow.get("state") == "browse_only":
        return PageState("view_only", "quiet")
    if workflow.get("state") == "cannot_start":
        return PageState("cannot_start", "attention", recovery_kind="files", primary_action="review_files")
    if workflow.get("state") == "extras_only":
        return PageState("extras_only", "attention")
    if workflow.get("state") == "movie_requested":
        return PageState("movie_requested", "quiet")
    if workflow.get("state") == "explicit_selection_required":
        return PageState("needs_file_choice", "attention", recovery_kind="files", primary_action="review_files")
    if workflow.get("needs_motion_choice"):
        return PageState("motion_held", "attention", primary_action="decide_motion")
    if workflow.get("state") == "no_work":
        return PageState("no_work", "quiet")
    if workflow.get("state") == "motion_held":
        return PageState("motion_held", "quiet")
    if lane == "processing":
        return PageState("making_season", "active", source_job=_source_job(encode_job, "encode"))
    file_states = object_dict(workflow.get("state_counts"))
    if file_states.keys() <= SETTLED_ITEM_STATES:
        if file_states.get("kept_original"):
            return PageState("finished", "success")
        if file_states.get("complete"):
            published = _timestamp(workflow.get("latest_promoted_at"))
            requested = _timestamp(sample_job.get("created_at"))
            if sample_status in SAMPLE_FAILED_STATUSES or (published and (requested is None or requested <= published)):
                return PageState("finished", "success")
    if lane == "attention" and (_file_needs_its_own_review(facts.encode_children or [encode_job])
                                or not _sample_answers_stop(sample_job, encode_job)):
        failure = _encode_failure(encode_job, facts.encode_children)
        return PageState(
            "needs_help",
            "attention",
            recovery_kind="season",
            primary_action=_stopped_season_action(failure, facts.encode_children),
            failure=failure,
            source_job=_source_job(encode_job, "encode"),
        )

    gate = review_gate(dict(calibration)) if calibration is not None else None
    browser_ready, review_recovery = _review_availability(calibration, gate)
    sample_active = sample_status in SAMPLE_RUNNING_STATUSES | SAMPLE_WAITING_STATUSES
    awaits_review = bool(gate and gate.get("status") == "needs_approval" and browser_ready and not sample_active)
    calibration_source = _calibration_source(facts.prefix, calibration, sample_job)

    if sample_status in SAMPLE_RUNNING_STATUSES:
        return PageState("making_test", "active", source_job=_source_job(sample_job, "sample"))
    if sample_status in SAMPLE_WAITING_STATUSES:
        progress = object_dict(sample_job.get("progress"))
        retry_at = _timestamp(progress.get("retry_not_before"))
        return PageState(
            "sample_waiting",
            "attention" if sample_status == "retry_backoff" else "quiet",
            wait_detail=progress.get("waiting_reason") if retry_at is None or retry_at > datetime.now(UTC) else None,
            source_job=_source_job(sample_job, "sample"),
        )
    if lane == "blocked" and not awaits_review:
        return PageState("needs_help", "attention", recovery_kind="files", primary_action="review_files")
    if sample_status in SAMPLE_FAILED_STATUSES:
        failure = sample_failure(sample_job)
        if failure in SIZE_GOAL_FAILURES and not facts.failed_comparison_ready:
            trace = object_dict(object_dict(sample_job.get("result")).get("target_size_trace"))
            impossible_goal = failure == "arithmetic_infeasible" or trace.get("selection_reason") in {
                "target_lower_bound_exceeds_source_relative_cap", "source_relative_cap_consumed_by_non_video_budget",
                "quality_safe_candidates_exceed_source_cap",
            }
            return PageState("needs_help", "attention", recovery_kind="test", primary_action="make_sample",
                             failure="sample_budget_unusable" if impossible_goal else "missing_clips",
                             source_job=_source_job(sample_job, "sample"))
        return PageState(
            "needs_help",
            "attention",
            recovery_kind="test",
            primary_action=(
                "choose_size" if failure in SIZE_GOAL_FAILURES
                else "retry_sample" if retryable_saved_sample_job(dict(sample_job))
                else "make_sample"
            ),
            failure=failure,
            source_job=_source_job(sample_job, "sample"),
        )
    if awaits_review:
        return PageState("ready_to_compare", "ready", primary_action="review_sample", source_job=calibration_source)

    if lane == "validate":
        return PageState("ready_to_check", "ready", primary_action=_workflow_action(workflow, "validate_outputs"))
    if lane == "promote":
        if _staged_files_block_finish(facts.staged_integrity):
            return PageState("finish_blocked", "attention")
        return PageState("ready_to_finish", "ready", primary_action=_workflow_action(workflow, "promote_outputs"))

    if lane == "complete" or workflow.get("state") == "complete":
        return PageState("finished", "success")

    if wait is not None and wait.measurement_reasons is not None:
        return PageState("waiting_for_measurement", "quiet", wait_detail=_measurement_wait_detail(wait.measurement_reasons))

    approval = facts.approval
    if approval is not None and approval.current and approval.contract is not None:
        if not facts.approval_review_blocked:
            motion_held = _motion_held_state(facts.lifecycle, workflow)
            if motion_held is not None:
                return motion_held
            return PageState(
                "ready_to_make",
                "ready",
                primary_action="queue_encode",
                source_job=SourceJob(
                    str(approval.calibration.get("accepted_sample_job_id") or ""),
                    "sample",
                    approval.prefix,
                    "approved",
                ),
            )
        if approval.prefix == facts.prefix and browser_ready:
            # The owner's review was rejected or measured facts now block it: review the sample again.
            return PageState("ready_to_compare", "ready", primary_action="review_sample", source_job=calibration_source)
    if calibration is not None and (
            review_recovery
            or (gate is not None and gate.get("status") == "missing_review_media")
            or (calibration.get("job_id") and not calibration.get("draft_hash") and not browser_ready)
    ):
        return PageState(
            "needs_help",
            "attention",
            recovery_kind="test",
            primary_action="make_sample",
            failure="missing_clips",
            source_job=calibration_source,
        )
    if follows_kind:
        return PageState("waiting_for_kind", "quiet", approval_source="kind", approval_kind=follows_kind)
    return PageState("needs_test", "quiet", primary_action="make_sample")


def _measurement_wait_detail(reasons: tuple[str, ...]) -> str | None:
    if not reasons:
        return None
    summaries = {plain_failure_summary(reason, failure_kind=reason) for reason in reasons}
    return "Measuring is blocked. " + " ".join(sorted(summary for summary in summaries if summary))


def folder_page_state(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str,
        workflow: Mapping[str, Any] | None,
        sources: PageStateSources,
        *,
        staged_integrity: Mapping[str, Any] | None = None,
        lifecycle: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The page state for one folder page."""
    facts = _facts(
        connection,
        config,
        prefix,
        workflow,
        sources,
        sample_job=load_latest_job(connection, prefix),
        load_calibration=cached_calibration_loader(sources.load_calibration_state),
        review_blocked=_review_blocked_checker(config, sources.load_advice_state),
        library_types=offered_library_types(config),
        staged_integrity=staged_integrity,
        lifecycle=lifecycle,
    )
    return decide_page_state(facts).to_payload()


def title_workflow(title: Mapping[str, Any], workflow: Mapping[str, Any]) -> dict[str, Any]:
    readiness = object_dict(title.get("profile_readiness")).get("state")
    lane = workflow.get("primary_lane")
    state = workflow.get("state")
    if readiness == "browse_only" or title.get("availability") == "browse_only":
        state = "browse_only"
    elif readiness == "blocked" or (lane != "complete" and title.get("promotion_conflicts")):
        state = "cannot_start"
    elif lane == "blocked" and state not in {"explicit_selection_required", "extras_only", "movie_requested"}:
        state = "cannot_start"
    elif state == "held":
        state = "motion_held" if all_held_for_motion(object_dict(workflow.get("counts"))) else "no_work"
    return {**workflow, "state": state, "needs_motion_choice": title.get("needs_motion_choice")}



def card_page_states(
        connection: DBClient,
        config: MediaforceConfig,
        cards: Iterable[tuple[str, Mapping[str, Any] | None, Mapping[str, Any] | None]],
        sources: PageStateSources,
) -> dict[str, dict[str, Any]]:
    """The page state each library card shows, as its folder page decides it, keyed by prefix.

    Cards carry no staged-file summary, so a card ready to finish does not check for blocked files.
    """
    card_list = list(cards)
    latest_jobs = load_latest_jobs_for_prefixes(connection, [prefix for prefix, _workflow, _lifecycle in card_list])
    load_calibration = cached_calibration_loader(sources.load_calibration_state)
    review_blocked = _review_blocked_checker(config, sources.load_advice_state)
    library_types = offered_library_types(config)
    return {
        prefix: decide_page_state(_facts(
            connection,
            config,
            prefix,
            workflow,
            sources,
            sample_job=latest_jobs.get(prefix),
            load_calibration=load_calibration,
            review_blocked=review_blocked,
            library_types=library_types,
            lifecycle=lifecycle,
        )).to_payload()
        for prefix, workflow, lifecycle in card_list
    }


def _facts(
        connection: DBClient,
        config: MediaforceConfig,
        prefix: str,
        workflow: Mapping[str, Any] | None,
        sources: PageStateSources,
        *,
        sample_job: Mapping[str, Any] | None,
        load_calibration: LoadCalibrationState,
        review_blocked: Callable[[EffectiveApproval], bool],
        library_types: dict[str, str],
        staged_integrity: Mapping[str, Any] | None = None,
        lifecycle: Mapping[str, Any] | None = None,
) -> PageStateFacts:
    source_job_id = str(object_dict(workflow).get("source_job_id") or "")
    encode_job = load_encode_job(connection, source_job_id) if source_job_id else None
    approval = effective_production_approval(config, prefix, load_calibration)
    calibration = load_calibration(config, prefix)
    wait = None
    if (season_prefix_of(config, prefix) == prefix
            and str(object_dict(sample_job).get("status") or "") not in SAMPLE_RUNNING_STATUSES | SAMPLE_WAITING_STATUSES):
        if approval is None:
            # A season in a library not set to compress follows no look; it says so instead of offering a sample.
            wait = (sample_wait(config, prefix, load_calibration) if look_group(library_types, prefix) == prefix
                    else SampleWait(measurement_reasons=("measurement_library_disabled",)))
        elif approval.kind is not None and approval.current and approval.contract is not None:
            wait = SampleWait(kind=approval.kind)
    return PageStateFacts(
        prefix=prefix,
        workflow=workflow,
        encode_job=encode_job,
        encode_children=(
            list_child_encode_jobs(connection, source_job_id)
            if encode_job is not None and encode_job.get("job_kind") == "folder"
            and object_dict(workflow).get("primary_lane") == "attention"
            else ()
        ),
        sample_job=sample_job if _is_sample_job(sample_job) else None,
        failed_comparison_ready=bool(failed_sample_comparison(sample_job or {}, config.paths.review_dir)),
        calibration=calibration,
        approval=approval,
        sample_wait=wait,
        approval_review_blocked=review_blocked(approval) if approval is not None and approval.current else False,
        staged_integrity=staged_integrity,
        lifecycle=lifecycle,
    )


def _review_blocked_checker(
        config: MediaforceConfig,
        load_advice_state: LoadAdviceState,
) -> Callable[[EffectiveApproval], bool]:
    """The review check queueing makes before it starts a run under an approval, once per approval."""
    blocked_by_prefix: dict[str, bool] = {}
    unmodified_kinds: dict[str, tuple[dict[str, Any], bool]] = {}

    def blocked(approval: EffectiveApproval) -> bool:
        if approval.prefix not in blocked_by_prefix:
            calibration = approval.calibration
            advice = object_dict(load_advice_state(config, approval.prefix))
            shared = unmodified_kinds.get(approval.kind) if approval.kind and not advice else None
            if shared is not None and shared[0] is calibration:
                return shared[1]
            contract = build_quality_risk_contract(
                prefix=approval.prefix,
                sample_item=object_dict(calibration.get("sample_item")),
                current_policy=object_dict(calibration.get("policy")),
                preview_policy=object_dict(calibration.get("policy")),
                operator_request=object_dict(advice.get("operator_request")) or None,
                calibration=calibration,
                advice_state=advice,
            )
            blocked_by_prefix[approval.prefix] = quality_risk_blocks_production(contract)
            if approval.kind and not advice:
                unmodified_kinds[approval.kind] = calibration, blocked_by_prefix[approval.prefix]
        return blocked_by_prefix[approval.prefix]

    return blocked


def _is_sample_job(job: Mapping[str, Any] | None) -> bool:
    return job is not None and str(job.get("lane") or job.get("mode") or "sample") == "sample"


def _source_job(job: Mapping[str, Any], kind: Literal["sample", "encode"]) -> SourceJob | None:
    job_id = str(job.get("job_id") or "")
    if not job_id:
        return None
    return SourceJob(job_id, kind, str(job.get("prefix") or ""), str(job.get("status") or ""))


def _calibration_source(
        prefix: str,
        calibration: Mapping[str, Any] | None,
        sample_job: Mapping[str, Any],
) -> SourceJob | None:
    job_id = str(object_dict(calibration).get("job_id") or "")
    if not job_id:
        return None
    if str(sample_job.get("job_id") or "") == job_id:
        return _source_job(sample_job, "sample")
    return SourceJob(job_id, "sample", prefix, "saved")


def _timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _sample_time(job: Mapping[str, Any]) -> datetime | None:
    """When the owner asked for a sample still in progress, or when a finished one ended."""
    if str(job.get("status") or "") in SAMPLE_RUNNING_STATUSES | SAMPLE_WAITING_STATUSES:
        return _timestamp(job.get("created_at"))
    return _timestamp(job.get("finished_at") or job.get("updated_at") or job.get("created_at"))


def _file_needs_its_own_review(runs: Sequence[Mapping[str, Any]]) -> bool:
    return any(no_reachable_quality_setting(str(run.get("error") or "")) or size_exception_question(run)
               for run in runs if run.get("status") in OWNER_CHILD_STATUSES)


def _sample_answers_stop(sample_job: Mapping[str, Any], encode_job: Mapping[str, Any]) -> bool:
    sample_at = _sample_time(sample_job) if sample_job else None
    stopped_at = _timestamp(
        encode_job.get("finished_at") or encode_job.get("last_failure_at") or encode_job.get("updated_at")
    )
    return sample_at is not None and stopped_at is not None and sample_at > stopped_at


def sample_review_status(sample_job: Mapping[str, Any], calibration: Mapping[str, Any] | None) -> str:
    status = str(sample_job.get("status") or "")
    if status not in SAMPLE_FAILED_STATUSES:
        return status
    accepted_at = _timestamp(object_dict(calibration).get("accepted_at"))
    failed_at = _sample_time(sample_job)
    return "completed" if accepted_at is not None and failed_at is not None and failed_at < accepted_at else status


def _review_availability(
        calibration: Mapping[str, Any] | None,
        gate: Mapping[str, Any] | None,
) -> tuple[bool, bool]:
    """Whether the saved sample can be compared in the browser, and whether it needs to be made again."""
    if calibration is None:
        return False, False
    pairs = [
        pair
        for pair in map(object_dict, object_list(calibration.get("review_pairs")))
        if object_dict(pair.get("source_clip")).get("path") and object_dict(pair.get("preview_clip")).get("path")
    ]
    browser_ready = calibration.get("browser_review_ready") is True
    if pairs and browser_ready:
        return True, False
    purged = any(
        calibration.get(flag) is True
        for flag in ("compare_clips_purged", "preview_clips_purged", "source_clips_purged")
    )
    download_ready = bool(pairs) or any(
        object_dict(clip).get("path") for clip in object_list(calibration.get("compare_clips"))
    )
    recovery = (
            purged
            or download_ready
            or browser_ready
            or calibration.get("review_media_ready") is True
            or object_dict(gate).get("status") == "missing_review_media"
    )
    return False, recovery


def _motion_held_state(lifecycle: Mapping[str, Any] | None, workflow: Mapping[str, Any]) -> PageState | None:
    """``motion_held`` when nothing the page offers would take or start a check for any file, and some
    file stays original for its motion pattern; None otherwise.

    What the page offers is queueing the scope, an override of its lifecycle holds when it has one,
    and a show's older-seasons action. A scope without a lifecycle payload reads its workflow counts.
    """
    if lifecycle is None:
        counts = object_dict(workflow.get("counts"))
        startable = int(counts.get("encode_candidates") or 0)
        held_for_motion = int(counts.get("motion_held") or 0)
        as_is = 0
    else:
        older = object_dict(lifecycle.get("older_seasons"))
        protected_startable = (
            int(lifecycle.get("held_candidate_count") or 0)
            - int(lifecycle.get("protected_motion_held_candidate_count") or 0)
            if lifecycle.get("can_override_holds")
            else 0
        )
        startable = (
            int(lifecycle.get("eligible_candidate_count") or 0)
            + int(lifecycle.get("motion_check_candidate_count") or 0)
            + protected_startable
            + int(older.get("candidate_count") or 0)
            + int(older.get("cadence_check_candidate_count") or 0)
        )
        held_for_motion = (
            int(lifecycle.get("motion_held_candidate_count") or 0)
            + int(lifecycle.get("protected_motion_held_candidate_count") or 0)
        )
        as_is = int(lifecycle.get("motion_as_is_candidate_count") or 0)
    if startable or not held_for_motion:
        return None
    if as_is:
        return PageState("motion_held", "attention", primary_action="decide_motion")
    return PageState("motion_held", "quiet")


def _workflow_action(workflow: Mapping[str, Any], action: PageAction) -> PageAction | None:
    next_action = object_dict(workflow.get("next_action"))
    return action if next_action.get("enabled") is not False else None


def _staged_files_block_finish(staged_integrity: Mapping[str, Any] | None) -> bool:
    summary = object_dict(staged_integrity)
    return bool(summary.get("database_truncated")) or int(summary.get("blocker_count") or 0) > 0


def sample_failure(job: Mapping[str, Any]) -> FailureKind:
    target_failure = sample_target_size_failure(dict(job))
    if target_failure is not None:
        return _SAMPLE_TARGET_FAILURES[target_failure]
    return _failure_from_error(job.get("error"))


def _stopped_season_action(failure: FailureKind, children: Sequence[Mapping[str, Any]]) -> PageAction:
    if failure == NO_QUALITY_SAFE_CANDIDATE:
        if any(unfinished_child_reason(run)[0] == "final_size_target_miss" for run in children if run.get("status") in OWNER_CHILD_STATUSES):
            return "choose_size"
        return "retry_encode" if _season_retry_would_remake_a_file(children) else "review_files"
    if failure in SIZE_GOAL_FAILURES:
        return "review_files" if any(map(size_exception_question, children)) else "choose_size"
    if failure == CONTAINMENT_UNPROVEN_FAILURE_KIND and not _season_retry_would_remake_a_file(children):
        return "check_computer"
    return "retry_encode"


def _season_retry_would_remake_a_file(children: Sequence[Mapping[str, Any]]) -> bool:
    retryable = (unfinished_child_reason(run) for run in children
                 if run.get("status") in OWNER_CHILD_STATUSES and not _held_for_an_unconfirmed_stop(run) and not size_exception_question(run))
    return any(needs_owner and reason not in {"final_size_target_miss", NO_QUALITY_SAFE_CANDIDATE} for reason, _label, needs_owner in retryable)


def _held_for_an_unconfirmed_stop(run: Mapping[str, Any]) -> bool:
    return run.get("status") in OWNER_CHILD_STATUSES and run.get("last_failure_kind") == CONTAINMENT_UNPROVEN_FAILURE_KIND


def _encode_failure(job: Mapping[str, Any], children: Sequence[Mapping[str, Any]]) -> FailureKind:
    runs = children or [job]
    if any(map(_held_for_an_unconfirmed_stop, runs)):
        return "containment_unproven"
    recorded = {unfinished_child_reason(run)[0] for run in runs if run.get("status") in OWNER_CHILD_STATUSES}
    error = str(job.get("error") or "")
    if no_reachable_quality_setting(error):
        return NO_QUALITY_SAFE_CANDIDATE
    if any(reason in error for reason in _ENCODE_QUALITY_FLOOR_REASONS):
        return "quality_conflict"
    for reason in _RECORDED_STOP_REASONS:
        if reason in recorded:
            return reason
    return _failure_from_error(error)


def _failure_from_error(error: Any) -> FailureKind:
    normalized = str(error or "").strip().lower()
    if not normalized:
        return "unexplained"
    if NO_QUALITY_SAFE_CANDIDATE in normalized:
        return NO_QUALITY_SAFE_CANDIDATE
    if "couldn’t make a playable comparison" in normalized:
        return "missing_clips"
    if "restart" in normalized or "interrupted" in normalized:
        return "restarted"
    if "permission" in normalized or "denied" in normalized:
        return "no_access"
    if "final output size missed the approved target band" in normalized:
        if "status=under_target" in normalized:
            return "size_under_target"
        if "status=over_target" in normalized:
            return "size_over_target"
        return "size_unverified"
    if "suitable crf" in normalized or "quality target" in normalized:
        return "goal_too_small"
    if "stopped" in normalized:
        return "stopped"
    return "other"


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
        LIBRARY_ITEM_PRESENT, library_items.c.media_root.in_(roots), library_items.c.status != "promoted",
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
