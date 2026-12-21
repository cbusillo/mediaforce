from alembic import op

revision = "20261221_0039"
down_revision = "20261220_0038"
branch_labels = None
depends_on = None

TRACKED = {
    "animation_sorts": "animation_sorts",
    "background_work_state": "background_work_state",
    "encode_queue_state": "encode_queue_state",
    "evidence_queue_state": "evidence_queue_state",
    "kept_titles": "kept_titles",
    "production_holds": "production_holds",
    "season_redos": "season_redos",
    "summary_encode_jobs": "encode_jobs",
    "summary_calibration_jobs": "calibration_jobs",
}
ENCODE_DECISIONS = (
    "prefix", "job_kind", "parent_job_id", "status", "manifest_path", "manifest_indexes_json",
    "item_count", "saved_profile_path", "host_json", "last_host_json", "error", "bypass_schedule",
    "attempt_count", "schedule_close_deadline_at", "retry_not_before", "waiting_reason", "terminal_reason",
    "last_failure_kind", "last_failure_at", "host_cooldown_until", "created_at", "started_at", "finished_at",
)
CALIBRATION_DECISIONS = (
    "prefix", "status", "lane", "action", "host_json", "notes", "policy_json", "sample_item_json",
    "seed_source", "seed_summary", "seed_prompt_version", "seed_raw_response", "seed_proposed_policy_json",
    "seed_applied_policy_json", "result_json", "error", "owner_pid", "created_at", "started_at", "finished_at",
)
JOB_DECISIONS = {
    "summary_encode_jobs": (ENCODE_DECISIONS, ("failure_analysis", "unfinished_breakdown")),
    "summary_calibration_jobs": (CALIBRATION_DECISIONS, ("retry_not_before", "waiting_reason")),
}
CHANGES = ("insert", "update", "delete")


def _job_decision_changed(fields: tuple[str, ...], progress_fields: tuple[str, ...]) -> str:
    columns = [f"OLD.{column} IS NOT NEW.{column}" for column in fields]
    for key in progress_fields:
        previous = f"CASE WHEN json_valid(OLD.progress_json) THEN json_extract(OLD.progress_json, '$.{key}') END"
        current = f"CASE WHEN json_valid(NEW.progress_json) THEN json_extract(NEW.progress_json, '$.{key}') END"
        columns.append(f"({previous}) IS NOT ({current})")
    return " OR ".join(columns)


def upgrade() -> None:
    for key, table in TRACKED.items():
        write = (
            f"INSERT INTO table_change_tokens (table_name, token) VALUES ('{key}', randomblob(16)) "
            "ON CONFLICT (table_name) DO UPDATE SET token = excluded.token"
        )
        for change in CHANGES:
            when = ""
            if change == "update" and (decision := JOB_DECISIONS.get(key)):
                when = f" WHEN {_job_decision_changed(*decision)}"
            op.execute(f"CREATE TRIGGER {key}_change_token_{change} AFTER {change} ON {table}{when} BEGIN {write}; END")
        op.execute(write)


def downgrade() -> None:
    for key in TRACKED:
        for change in CHANGES:
            op.execute(f"DROP TRIGGER {key}_change_token_{change}")
        op.get_bind().exec_driver_sql("DELETE FROM table_change_tokens WHERE table_name = ?", (key,))
