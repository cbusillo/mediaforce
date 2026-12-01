from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
import json
from typing import Any

from sqlalchemy import select

from mediaforce.core.db import DBClient, open_readonly_db
from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db_tables import encode_jobs, item_events
from mediaforce.core.type_defs import object_dict
from mediaforce.core.evidence import stable_policy_hash
from mediaforce.encoding.encode_queue import EncodeRunFile, RUNNABLE_ENCODE_JOB_KINDS, load_encode_job
from mediaforce.encoding.quality import quality_timing_args
from mediaforce.tuning.target_size_search import SIZE_SEARCH_METHOD_VERSION
from mediaforce.web.runtime.file_encode_outcomes import file_encode_outcomes
from mediaforce.web.runtime.encode_runtime import stopped_size_search_file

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
            queue(file.rel_path, outcome.job["job_id"])


def prepare_changed_search(
        connection: DBClient, file: EncodeRunFile, job: Mapping[str, Any], previous: Mapping[str, Any],
        current: dict[str, Any], computers: Sequence[dict[str, Any]],
) -> bool:
    policy = object_dict(previous.get("resolved_policy"))
    baseline = previous.get("size_search_base_policy") or stable_policy_hash(policy)
    if policy and baseline != stable_policy_hash(current.get("resolved_policy")):
        return True
    if previous.get("source_fingerprint") and current.get("source_fingerprint") and current["source_fingerprint"] != previous["source_fingerprint"]:
        return True
    if previous.get("size_search_base_policy"):
        current.update({field: previous[field] for field in ("size_search_base_policy", "resolved_policy", "stream_budget_ledger",
                                                             "compression_escalation")})
    if previous.get("cadence_decision") and current.get("cadence_decision") and (
            previous["cadence_decision"].get("transform") != current["cadence_decision"].get("transform")):
        return True
    tried = dict(object_dict(previous.get("size_search_computers")))
    events = connection.execute(select(item_events.c.details_json, item_events.c.created_at).where(
        item_events.c.library_item_id == file.library_item_id, item_events.c.event_type == "encoding_needs_review",
    ).order_by(item_events.c.id.desc()))
    measured: dict[str, str | None] = {}
    for details, recorded_at in events:
        event = json.loads(details)
        trace = object_dict(event.get("target_size_trace"))
        if not trace or event.get("encode_job_id") != job["job_id"]:
            continue
        if event.get("search_policy_hash") and event["search_policy_hash"] != stable_policy_hash(policy):
            continue
        video_filter = object_dict(trace.get("transform_plan")).get("video_filter")
        metric = str(object_dict(trace.get("quality_floor")).get("metric") or "").lower()
        timing = quality_timing_args(video_filter, metric)
        previous_timing = trace.get("measurement_timing")
        if previous_timing is None and timing and datetime.fromisoformat(recorded_at).astimezone(UTC) < _NATIVE_TIMING_FIX:
            previous_timing = []
        if not measured and (previous_timing is not None and previous_timing != timing or
                             trace.get("search_method", SIZE_SEARCH_METHOD_VERSION) != SIZE_SEARCH_METHOD_VERSION):
            return True
        if key := event.get("encode_host_key"):
            measured.setdefault(key, event.get("size_search_tools"))
    tried.update(measured)
    if not measured:
        return False
    library = file.rel_path.partition("/")[0]
    for computer in computers:
        key = computer.get("key")
        if (not key or not computer.get("queue_active") or
                computer.get("allowed_libraries") and library not in computer["allowed_libraries"]):
            continue
        tools = computer.get("size_search_tools")
        if key not in tried or (tools and tried[key] and tools != tried[key]):
            current["size_search_computers"] = tried
            current["size_search_computer"] = key
            return True
    return False
