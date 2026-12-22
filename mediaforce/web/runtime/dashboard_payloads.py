from collections.abc import Callable
from typing import Any

from mediaforce.tuning.calibration_jobs import list_queue_summary
from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import open_db
from mediaforce.encoding.encode_queue import count_running_encode_runs, load_queue_state
from mediaforce.ops.job_runtime import calibration_job_progress_payload


def deployment_queue_payload(
        config: MediaforceConfig,
        *,
        load_scan_status: Callable[..., dict[str, Any] | None],
) -> dict[str, Any]:
    with open_db(config.paths.db_path) as connection:
        scan_job = load_scan_status(connection, config, prefix=None)
        calibration_queue = list_queue_summary(connection)
        for lane in ("sample", "full"):
            for job in calibration_queue[lane]["running"]:
                job["progress"] = calibration_job_progress_payload(connection, job)
        encode_queue = {"state": load_queue_state(connection), "running_count": count_running_encode_runs(connection)}
    return {
        "scan_job": scan_job,
        "calibration_queue": {
            lane: {key: calibration_queue[lane][key] for key in ("running", "running_count")}
            for lane in ("sample", "full")
        },
        "encode_queue": encode_queue,
    }
