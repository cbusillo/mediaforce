from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert

from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import open_db
from mediaforce.core.db_tables import encode_jobs, kept_titles, library_items
from mediaforce.core.utils import timestamp
from mediaforce.encoding.encode_queue import (
    QUEUED_ENCODE_JOB_STATUSES, RUNNABLE_ENCODE_JOB_KINDS, load_encode_job, remove_kept_encode_files, stop_pending_scope_encodes,
)
from mediaforce.library.evidence_queue import release_kept_motion_work
from mediaforce.library.media_scopes import resolve_media_scope, scope_ancestor_prefixes, scope_rel_path_filter
from mediaforce.web.runtime.encode_runtime import sync_encode_job_parent
from mediaforce.tuning.calibration_jobs import stop_kept_title_samples

TITLE_KINDS = {"tv_series", "movie_title", "movie_file"}


def set_title_choice(config: MediaforceConfig, prefix: str, keep: bool) -> dict[str, Any]:
    with open_db(config.paths.db_path) as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        scope = resolve_media_scope(connection, prefix, library_types=config.library_type_map)
        if scope.kind not in TITLE_KINDS or not connection.scalar(
            select(library_items.c.id).where(scope_rel_path_filter(library_items.c.rel_path, scope)).limit(1)
        ):
            return {"ok": False, "message": "Choose a show or movie from the library."}
        if keep:
            now = timestamp()
            connection.execute(insert(kept_titles).values(prefix=scope.prefix, kept_at=now).on_conflict_do_nothing())
            stop_pending_scope_encodes(connection, scope.prefix, "kept_original", now)
            wider_jobs = connection.scalars(select(encode_jobs.c.job_id).where(
                encode_jobs.c.prefix.in_(["", *scope_ancestor_prefixes(scope.prefix)]),
                encode_jobs.c.job_kind.in_(RUNNABLE_ENCODE_JOB_KINDS), encode_jobs.c.status.in_(QUEUED_ENCODE_JOB_STATUSES),
            )).all()
            for job_id in wider_jobs:
                job = load_encode_job(connection, job_id)
                if job and remove_kept_encode_files(connection, job, now):
                    sync_encode_job_parent(connection, job)
            release_kept_motion_work(connection, updated_at=now)
            stop_kept_title_samples(connection, now)
        else:
            connection.execute(delete(kept_titles).where(kept_titles.c.prefix == scope.prefix))
    return {"ok": True}
