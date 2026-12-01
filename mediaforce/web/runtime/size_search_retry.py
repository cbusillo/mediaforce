import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from mediaforce.core.config import MediaforceConfig, with_folder_policy_override
from mediaforce.core.db import DBClient, open_readonly_db
from mediaforce.core.db_tables import encode_jobs, item_events, library_items
from mediaforce.core.evidence import stable_policy_hash, stable_source_id
from mediaforce.core.type_defs import object_dict
from mediaforce.encoding.cadence import cadence_manifest_payload
from mediaforce.encoding.encode_queue import EncodeRunFile, RUNNABLE_ENCODE_JOB_KINDS, load_encode_job, untried_size_search_computer
from mediaforce.encoding.quality import quality_timing_args
from mediaforce.library.evidence_state import parse_evidence_summary
from mediaforce.tuning.target_size_search import SIZE_SEARCH_METHOD_VERSION
from mediaforce.web.runtime.file_encode_outcomes import file_encode_outcomes, stopped_search_item
from mediaforce.web.runtime.production_approval import approved_production_policy, cached_calibration_loader, LoadCalibrationState, production_calibration
from mediaforce.web.runtime.encode_runtime import stopped_size_search_file

LOGGER = logging.getLogger(__name__)
_NATIVE_TIMING_FIX = datetime(2026, 12, 1, 14, 21, tzinfo=UTC)


def retry_changed_size_searches(
        config: MediaforceConfig, queue: Callable[[str, str], Any], load_calibration: LoadCalibrationState,
        load_computers: Callable[[DBClient, MediaforceConfig], list[dict[str, Any]]],
) -> None:
    changed = []
    load = cached_calibration_loader(load_calibration)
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
        computers = load_computers(connection, config) if outcomes else []
        for outcome in outcomes.values():
            file = outcome.size_search_file
            if not file:
                continue
            try:
                prefix, calibration = production_calibration(config, file.rel_path, load)
                if calibration:
                    effective = with_folder_policy_override(config, prefix, approved_production_policy(config, prefix, calibration))
                    _, item = stopped_search_item(outcome.job, file)
                    if prepare_changed_search(connection, file, outcome.job, item, effective, computers) is not None:
                        changed.append((file.rel_path, outcome.job["job_id"]))
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, SQLAlchemyError):
                LOGGER.exception("Could not reconsider the size search for %s", file.rel_path)
    for path, job_id in changed:
        try:
            queue(path, job_id)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, SQLAlchemyError):
            LOGGER.exception("Could not queue the changed size search for %s", path)


def _method_changed(trace: dict[str, Any], recorded_at: str) -> bool:
    video_filter = object_dict(trace.get("transform_plan")).get("video_filter")
    metric = str(object_dict(trace.get("quality_floor")).get("metric") or "").lower()
    timing = quality_timing_args(video_filter, metric)
    if trace.get("search_method", 1) != SIZE_SEARCH_METHOD_VERSION:
        return True
    if "measurement_timing" in trace:
        return timing != trace["measurement_timing"]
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
    evidence_job = str(job["job_id"])
    previous_job = str(previous.get("size_search_evidence_job") or "")
    events = connection.execute(select(item_events.c.details_json, item_events.c.created_at).where(
        item_events.c.library_item_id == file.library_item_id, item_events.c.event_type == "encoding_needs_review",
    ).order_by(item_events.c.id.desc()))
    prior = object_dict(previous.get("size_search_computers"))
    hosts = set(prior.get("hosts", []))
    tools = set(prior.get("tools", []))
    versioned_hosts = set(prior.get("versioned_hosts", []))
    attempts: dict[str, list[tuple[dict[str, Any], str]]] = {}
    policy_hash = stable_policy_hash(policy)
    for details, date in events:
        event = parse_evidence_summary(details) or {}
        event_job = str(event.get("encode_job_id") or "")
        if not event_job or event_job not in (evidence_job, previous_job) or not event.get("target_size_trace"):
            continue
        if not event.get("search_policy_hash") or event["search_policy_hash"] == policy_hash:
            attempts.setdefault(event_job, []).append((event, date))
    if evidence_job not in attempts and previous_job:
        evidence_job = previous_job
    measurements = attempts.get(evidence_job)
    if not measurements:
        return None
    latest, date = measurements[0]
    if _method_changed(object_dict(latest["target_size_trace"]), date):
        return fields
    for event, _ in measurements:
        computer_key = str(event.get("encode_host_key") or "")
        if computer_key:
            hosts.add(computer_key)
            if version := event.get("size_search_tools"):
                tools.add(version)
                versioned_hosts.add(computer_key)
    if not hosts:
        return None
    tried = {"hosts": sorted(hosts), "tools": sorted(tools), "versioned_hosts": sorted(versioned_hosts)}
    library = file.rel_path.partition("/")[0]
    if any(untried_size_search_computer(computer, tried, library) for computer in computers):
        return {**fields, "size_search_computers": tried, "size_search_evidence_job": evidence_job}
    return None
