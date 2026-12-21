import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from typing import Any

from test_app_window import _encode_job, connection
from test_kind_approvals import _config

from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient
from mediaforce.core.db_tables import encode_jobs
from mediaforce.encoding.duration_estimate import EncodeDurationSample
from mediaforce.library.media_scopes import catalog_media_names
from mediaforce.encoding.encode_queue import save_queue_state
from mediaforce.web.runtime.app_activity import work_forecast as _work_forecast
from mediaforce.web.runtime.app_computers import running_file, open_windows, work_windows
from mediaforce.web.runtime.encode_scheduler import encode_queue_schedule_profiles, schedule_policy_deps

NOW = datetime(2026, 10, 31, 14, 0, tzinfo=UTC)


def work_forecast(
        connection: DBClient, config: MediaforceConfig, computers: list[dict[str, Any]], *, observed_at: datetime,
        next_season: str | None, storage_admits_work: bool, running_files: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    return _work_forecast(connection, config, work_windows(config, computers, observed_at).rows, observed_at=observed_at,
                          next_season=next_season, storage_admits_work=storage_admits_work, running_files=running_files)


def _queued_file(
        connection: DBClient, tmp_path: Path, prefix: str, duration: float | None,
        *, status: str = "queued", video: dict[str, Any] | None = None, filename: str = "episode.mkv",
) -> None:
    _encode_job(connection, prefix, status=status)
    manifest = tmp_path / f"{prefix.replace('/', '-')}.json"
    manifest.write_text(json.dumps({"items": [{
        "rel_path": f"{prefix}/{filename}", "duration_seconds": duration, "resolved_policy": {"video": video or {}},
    }]}))
    connection.execute(encode_jobs.update().where(encode_jobs.c.prefix == prefix).values(manifest_path=str(manifest)))
    connection.commit()


def _computer(schedule_profile: str = "always") -> dict[str, Any]:
    return {"key": "mini", "label": "Mini", "available": True, "capabilities": ["encode_queue"],
            "allowed_libraries": ["TV"], "max_parallel_encodes": 1, "running_jobs": [],
            "schedule_profile": schedule_profile, "timezone": "UTC"}


def _daytime_window(config: MediaforceConfig) -> None:
    config.raw["encode_queue"] = {"schedule_profiles": [{
        "key": "daytime", "mode": "night", "start_hour": 14, "end_hour": 19, "timezone": "host_local",
    }]}


def test_night_window_uses_real_hours_across_clock_change(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.raw["encode_queue"] = {"schedule_profiles": [{
        "key": "night", "label": "Night", "mode": "night", "start_hour": 0, "end_hour": 5,
        "days_of_week": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], "timezone": "host_local",
    }]}
    policy = encode_queue_schedule_profiles(config, schedule_policy_deps())["night"]
    windows = open_windows({"timezone": "America/New_York"}, policy, NOW, NOW.replace(day=1, month=11))
    assert len(windows) == 1
    start, end = (datetime.fromisoformat(windows[0][key]) for key in ("starts_at", "ends_at"))
    assert (end - start).total_seconds() == 6 * 3600
    assert start.hour == 4
    assert end.hour == 10


def test_running_progress_keeps_unknown_finish_and_names_the_file(connection: DBClient) -> None:
    file_name = catalog_media_names(connection, {"tv": "tv"})
    job: dict[str, Any] = {"job_id": "a", "prefix": "tv/Show/Season 2", "progress": {
        "eta_seconds": None, "current_item_rel_path": "tv/Show/Season 2/Show.S02E03.mkv", "percent_complete": 4,
    }}
    running = running_file(job, NOW, file_name)
    assert running["finishes_at"] is None
    assert running["title"] == "Show, Season 2, Episode 3"
    assert running["progress"] == 0.04
    job["progress"].update(eta_seconds=600, updated_at=NOW.isoformat())
    finish = running_file(job, NOW, file_name)["finishes_at"]
    assert datetime.fromisoformat(finish) == NOW + timedelta(minutes=10)
    assert running_file(job, NOW + timedelta(minutes=1), file_name)["finishes_at"] == finish
    assert running_file(job, NOW + timedelta(minutes=10), file_name)["finishes_at"] is None


def test_forecast_preserves_jobs_without_changing_queue_and_honors_pause(connection: DBClient, tmp_path: Path) -> None:
    config = _config(tmp_path)
    prefix = "tv/Show/Season 1"
    _queued_file(connection, tmp_path, prefix, 120)
    computer = _computer()
    sample = EncodeDurationSample(host_key="mini", host_label="Mini", encode_realtime_factor=1.0, quality_overhead_seconds=10)
    with patch("mediaforce.web.runtime.app_activity.load_encode_duration_samples", return_value=(sample,)):
        facts = work_forecast(connection, config, [computer], observed_at=NOW, next_season="tv/Next/Season 1", storage_admits_work=True, running_files={})
        assert facts["lined_up"][0]["computer_key"] == "mini"
        assert datetime.fromisoformat(facts["lined_up"][0]["starts_at"]) == NOW
        assert facts["next_season"]["show"] == "Next"
        save_queue_state(connection, {"queue_name": "heavy", "is_paused": True, "stop_requested": False, "updated_at": NOW.isoformat()})
        paused = work_forecast(connection, config, [computer], observed_at=NOW, next_season=None, storage_admits_work=True, running_files={})
        assert paused["lined_up"][0]["starts_at"] is None
        assert paused["lined_up"][0]["waiting_code"]
        assert connection.execute(encode_jobs.select()).mappings().one()["status"] == "queued"


def test_away_computer_and_missing_history_never_get_an_assignment(connection: DBClient, tmp_path: Path) -> None:
    _encode_job(connection, "tv/Show/Season 1", status="queued")
    computer = {"key": "away", "available": False, "capabilities": ["encode_queue"], "schedule_profile": "always"}
    result = work_forecast(connection, _config(tmp_path), [computer], observed_at=NOW, next_season=None, storage_admits_work=True, running_files={})
    assert result["computers"][0]["windows"]
    assert result["lined_up"][0]["computer_key"] is None
    assert result["lined_up"][0]["starts_at"] is None


def test_held_attempts_are_not_lined_up_or_changed(connection: DBClient, tmp_path: Path) -> None:
    _encode_job(connection, "tv/Finished/Season 1", status="needs_attention")
    result = work_forecast(connection, _config(tmp_path), [], observed_at=NOW, next_season=None, storage_admits_work=True, running_files={})
    assert not result["lined_up"]
    assert connection.execute(encode_jobs.select()).mappings().one()["status"] == "needs_attention"


@pytest.mark.parametrize("first_duration", [None, 100_000])
def test_unknown_or_long_front_file_cannot_give_later_files_an_early_start(
        connection: DBClient, tmp_path: Path, first_duration: float | None,
) -> None:
    for index, duration in enumerate((first_duration, 120)):
        _queued_file(connection, tmp_path, f"tv/Show/Season {index + 1}", duration)
    computer = _computer()
    sample = EncodeDurationSample(host_key="mini", host_label="Mini", encode_realtime_factor=1, quality_overhead_seconds=10)
    with patch("mediaforce.web.runtime.app_activity.load_encode_duration_samples", return_value=(sample,)):
        result = work_forecast(connection, _config(tmp_path), [computer], observed_at=NOW, next_season=None, storage_admits_work=True, running_files={})
    first, second = result["lined_up"]
    assert second["starts_at"] is None
    if first_duration is None:
        assert first["starts_at"] is None
    else:
        assert datetime.fromisoformat(first["starts_at"]) == NOW
        assert datetime.fromisoformat(first["finishes_at"]) > datetime.fromisoformat(result["ends_at"])


@pytest.mark.parametrize(("duration", "video", "quality_overhead"), [
    (100_000, {}, 10),
    (900, {"thorough": True, "sample_every": "60s", "sample_duration": "300s"}, None),
], ids=["long_file", "thorough_manifest_without_library_id"])
def test_known_manifest_estimate_that_does_not_fit_leaves_room_for_later_work(
        connection: DBClient, tmp_path: Path, duration: float, video: dict[str, Any], quality_overhead: float | None,
) -> None:
    config = _config(tmp_path)
    _daytime_window(config)
    long_prefix, short_prefix = "tv/Long/Season 1", "tv/Short/Season 1"
    _queued_file(connection, tmp_path, long_prefix, duration, video=video)
    _queued_file(connection, tmp_path, short_prefix, 120)
    sample = EncodeDurationSample(host_key="mini", host_label="Mini", encode_realtime_factor=1, quality_overhead_seconds=quality_overhead)
    with patch("mediaforce.web.runtime.app_activity.load_encode_duration_samples", return_value=(sample,)):
        result = work_forecast(connection, config, [_computer("daytime")], observed_at=NOW, next_season=None, storage_admits_work=True, running_files={})
    by_prefix = {file["prefix"]: file for file in result["lined_up"]}
    assert by_prefix[long_prefix]["starts_at"] is None
    assert datetime.fromisoformat(by_prefix[short_prefix]["starts_at"]) == NOW


@pytest.mark.parametrize("retry_delay", [600, 90_000])
def test_retry_check_does_not_claim_or_block_a_computer(
        connection: DBClient, tmp_path: Path, retry_delay: int,
) -> None:
    retry_prefix, queued_prefix = "tv/Retry/Season 1", "tv/Queued/Season 1"
    _queued_file(connection, tmp_path, retry_prefix, 120, status="retry_backoff")
    _queued_file(connection, tmp_path, queued_prefix, 120)
    connection.execute(encode_jobs.update().where(encode_jobs.c.prefix == retry_prefix).values(
        retry_not_before=(NOW + timedelta(seconds=retry_delay)).isoformat(), waiting_reason="Waiting for its computer to return",
    ))
    connection.commit()
    sample = EncodeDurationSample(host_key="mini", host_label="Mini", encode_realtime_factor=1, quality_overhead_seconds=10)
    with patch("mediaforce.web.runtime.app_activity.load_encode_duration_samples", return_value=(sample,)):
        result = work_forecast(connection, _config(tmp_path), [_computer()], observed_at=NOW, next_season=None, storage_admits_work=True, running_files={})
    by_prefix = {file["prefix"]: file for file in result["lined_up"]}
    assert by_prefix[retry_prefix]["starts_at"] is None
    assert by_prefix[retry_prefix]["computer_key"] is None
    assert by_prefix[retry_prefix]["waiting_code"]
    assert datetime.fromisoformat(by_prefix[queued_prefix]["starts_at"]) == NOW
    assert connection.execute(encode_jobs.select().where(encode_jobs.c.prefix == retry_prefix)).mappings().one()["status"] == "retry_backoff"


def test_activity_names_queued_and_running_files_across_library_types(connection: DBClient, tmp_path: Path) -> None:
    config = _config(tmp_path)
    for key, kind in (("cinema", "movie"), ("trips", "other")):
        config.raw["media"]["libraries"].append({"key": key, "type": kind, "path": str(tmp_path / key)})
    cases = [
        ("tv/Series/Season 2", "Series.S02E24.1080p.BDRip.mkv", "Series, Season 2, Episode 24"),
        ("cinema/Concert", "Concert.Extras.1080p.BluRay.mkv", "Concert, Extras"),
        ("trips/Coast", "Sunset_6K_H265_LR_180.mp4", "Sunset"),
    ]
    computer = _computer()
    for prefix, name, _ in cases:
        _queued_file(connection, tmp_path, prefix, 120, filename=name)
        computer["running_jobs"].append({"job_id": prefix, "prefix": prefix, "progress": {"current_item_rel_path": f"{prefix}/{name}"}})
    facts = work_forecast(connection, config, [computer], observed_at=NOW, next_season=None, storage_admits_work=False, running_files={})
    file_name = catalog_media_names(connection, config.library_type_map)
    running = [running_file(job, NOW, file_name) for job in computer["running_jobs"]]
    for rows in (facts["lined_up"], running):
        assert {row["prefix"]: row["title"] for row in rows} == {prefix: title for prefix, _, title in cases}
