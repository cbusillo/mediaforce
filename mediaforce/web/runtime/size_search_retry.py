import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient, open_readonly_db
from mediaforce.core.db_tables import encode_jobs, item_events, library_items
from mediaforce.core.evidence import stable_policy_hash, stable_source_id
from mediaforce.core.type_defs import object_dict
from mediaforce.encoding.cadence import cadence_manifest_payload
from mediaforce.encoding.encode_queue import EncodeRunFile, RUNNABLE_ENCODE_JOB_KINDS, load_encode_job, untried_size_search_computer
from mediaforce.encoding.quality import quality_timing_args
from mediaforce.library.evidence_state import parse_evidence_summary
from mediaforce.tuning.target_size_search import SIZE_SEARCH_METHOD_VERSION
from mediaforce.web.runtime.file_encode_outcomes import file_encode_outcomes
from mediaforce.web.runtime.encode_runtime import stopped_size_search_file

LOGGER = logging.getLogger(__name__)
_NATIVE_TIMING_FIX = datetime(2026, 12, 1, 14, 21, tzinfo=UTC)


def retry_changed_size_searches(config: MediaforceConfig, queue: Callable[[str, str], Any]) -> None:
    with open_readonly_db(config.paths.db_path) as connection:
        rows = connection.execute(select(encode_jobs.c.job_id).where(
            encode_jobs.c.status.in_(("needs_attention", "failed")), encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS),
        ))
        files = {}
        for job_id in rows.scalars():
            job = load_encode_job(connection, job_id)
            if job and (file := stopped_size_search_file(job)):
                files[file.library_item_id] = file.rel_path
        outcomes = file_encode_outcomes(connection, files, config=config)
    for outcome in outcomes.values():
        if file := outcome.size_search_file:
            try:
                queue(file.rel_path, outcome.job["job_id"])
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, SQLAlchemyError):
                LOGGER.exception("Could not reconsider the size search for %s", file.rel_path)


def _method_changed(trace: dict[str, Any], recorded_at: str) -> bool:
    video_filter = object_dict(trace.get("transform_plan")).get("video_filter")
    metric = str(object_dict(trace.get("quality_floor")).get("metric") or "").lower()
    timing = quality_timing_args(video_filter, metric)
    if "measurement_timing" in trace:
        return timing != trace["measurement_timing"] or trace.get("search_method") != SIZE_SEARCH_METHOD_VERSION
    if not timing:
        return False
    try:
        date = datetime.fromisoformat(recorded_at)
    except ValueError:
        return False
    return date.tzinfo is not None and date < _NATIVE_TIMING_FIX


def prepare_changed_search(
        connection: DBClient, file: EncodeRunFile, job: Mapping[str, Any], previous: Mapping[str, Any],
        config: MediaforceConfig, computers: Sequence[dict[str, Any]],
) -> dict[str, Any] | None:
    source = connection.execute(select(library_items.c.fingerprint, library_items.c.cadence_summary_json)
                                .where(library_items.c.id == file.library_item_id)).one_or_none()
    if source is None:
        return None
    if previous.get("source_fingerprint") and source.fingerprint and source.fingerprint != previous["source_fingerprint"]:
        return {}
    fresh = config.resolve_policy(file.rel_path)
    policy = object_dict(previous.get("resolved_policy"))
    escalation = object_dict(previous.get("compression_escalation"))
    baseline = previous.get("size_search_base_policy") or object_dict(escalation.get("evidence")).get("policy_hash")
    if baseline:
        comparable = {key: fresh.get(key) for key in policy}
        if "planning" in comparable:
            comparable["planning"] = policy["planning"]
        if baseline != stable_policy_hash(comparable):
            return {}
    elif any(part in policy and policy[part] != fresh.get(part) for part in ("video", "audio", "subtitle")):
        return {}
    fields = ({key: previous[key] for key in ("resolved_policy", "compression_escalation", "stream_budget_ledger")}
              if escalation and previous.get("stream_budget_ledger") else {})
    if fields:
        fields["size_search_base_policy"] = baseline
    _, cadence = cadence_manifest_payload(parse_evidence_summary(source.cadence_summary_json),
                                          source_id=stable_source_id(previous), source_fingerprint=source.fingerprint)
    transform = object_dict(previous.get("cadence_decision")).get("transform")
    if transform and cadence.get("transform") and transform != cadence["transform"]:
        return fields
    evidence_job = (previous.get("size_search_evidence_job") if not job.get("attempt_count") else None) or job["job_id"]
    events = connection.execute(select(item_events.c.details_json, item_events.c.created_at).where(
        item_events.c.library_item_id == file.library_item_id, item_events.c.event_type == "encoding_needs_review",
    ).order_by(item_events.c.id.desc()))
    measured: dict[str, str | None] = {}
    for details, recorded_at in events:
        event = parse_evidence_summary(details) or {}
        trace = object_dict(event.get("target_size_trace"))
        if not trace or event.get("encode_job_id") != evidence_job:
            continue
        if event.get("search_policy_hash") and event["search_policy_hash"] != stable_policy_hash(policy):
            continue
        if not measured and _method_changed(trace, recorded_at):
            return fields
        computer_key = str(event.get("encode_host_key") or "")
        if computer_key:
            measured.setdefault(computer_key, str(event.get("size_search_tools") or "") or None)
    if not measured:
        return None
    tried = {**object_dict(previous.get("size_search_computers")), **measured}
    library = file.rel_path.partition("/")[0]
    if any(computer.get("queue_active") and (not computer.get("allowed_libraries") or library in computer["allowed_libraries"])
           and untried_size_search_computer(computer, tried) for computer in computers):
        return {**fields, "size_search_computers": tried, "size_search_evidence_job": evidence_job}
    return None
