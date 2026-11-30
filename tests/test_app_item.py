import errno
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from storage_outage import storage_outage

from sqlalchemy import select

from mediaforce.core.config import ConfigPaths, MediaforceConfig
from mediaforce.core.db import DBClient, open_db, reset_engine_cache
from mediaforce.core.db_tables import calibration_jobs, encode_jobs, item_events, library_items, motion_keep_decisions, staged_artifacts
from mediaforce.encoding.encode_queue import load_encode_job
from mediaforce.library.source_intake import queue_original_intake
from mediaforce.library.representatives import load_representative_candidate_rows
from mediaforce.tuning.calibration_jobs import sample_failures_in_a_row
from mediaforce.web.runtime.title_choice import set_title_choice
from mediaforce.encoding.staging import FAR_BELOW_PREDICTION_CHECK
from mediaforce.web.runtime.app_item import item_payload, player_source

SEASON = "tv/Show/Season 1"
NOW = "2026-10-25T12:00:00+00:00"


@pytest.fixture
def config(tmp_path: Path) -> Iterator[MediaforceConfig]:
    yield MediaforceConfig(
        raw={
            "video": {}, "audio": {}, "subtitle": {}, "planning": {}, "overrides": [],
            "media": {"libraries": [{"key": "tv", "path": str(tmp_path / "tv"), "type": "tv"}],
                      "staging_root": str(tmp_path / "staging")},
        },
        paths=ConfigPaths(
            project_root=tmp_path, config_path=tmp_path / "config.toml", db_path=tmp_path / "library.sqlite3",
            run_manifest_dir=tmp_path / "runs", web_state_dir=tmp_path / "web", review_dir=tmp_path / "review",
            runtime_settings_path=tmp_path / "runtime.json", runtime_reservation_dir=tmp_path / "reservations",
        ),
    )
    reset_engine_cache()


def _episode(connection: DBClient, root: Path, number: int, *, size: int, status: str = "discovered") -> int:
    rel_path = f"{SEASON}/Show.S01E{number:02d}.mkv"
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"N" * size)
    connection.execute(library_items.insert().values(
        source_path=str(path), rel_path=rel_path, media_root="tv", parent_dir=SEASON, file_name=path.name,
        container=".mkv", size_bytes=size, mtime_ns=1, fingerprint=rel_path, audio_summary_json="[]",
        subtitle_summary_json="[]", status=status, last_scan_id="scan", discovered_at=NOW, last_seen_at=NOW,
        updated_at=NOW,
    ))
    return connection.execute(select(library_items.c.id).where(library_items.c.rel_path == rel_path)).scalar_one()


def _replaced(connection: DBClient, root: Path, number: int, *, size: int, original_size: int) -> int:
    item_id = _episode(connection, root, number, size=size, status="promoted")
    backup = root / "archive" / SEASON / f"Show.S01E{number:02d}.mp4"
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_bytes(b"O" * original_size)
    connection.execute(staged_artifacts.insert().values(
        library_item_id=item_id, staging_path=str(root / "staging" / f"{number}.mkv"), source_size_bytes=original_size,
        bytes_saved=original_size - size, promoted_at=NOW, archived_source_path=str(backup), updated_at=NOW,
    ))
    return item_id


def test_a_season_lists_each_episode_with_its_sizes_and_backup(config: MediaforceConfig, tmp_path: Path) -> None:
    with open_db(config.paths.db_path) as connection:
        waiting = _episode(connection, tmp_path, 2, size=900)
        replaced = _replaced(connection, tmp_path, 1, size=100, original_size=700)
        connection.commit()

    facts = item_payload(config, SEASON, sound=lambda _prefix: None)

    assert facts is not None
    assert (facts["show"], facts["season"], facts["show_prefix"]) == ("Show", 1, "tv/Show")
    first, second = facts["files"]
    assert (first["library_item_id"], first["episode"], first["stage"]) == (replaced, 1, "published")
    assert (first["bytes"], first["original_bytes"], first["original_backup"]) == (100, 700, True)
    assert (second["library_item_id"], second["episode"], second["original_bytes"], second["original_backup"]) == (
        waiting, 2, None, False)


def test_leaving_a_title_keeps_future_episodes_and_restores_only_the_title_choice(config: MediaforceConfig, tmp_path: Path) -> None:
    title = "tv/Show"
    with open_db(config.paths.db_path) as connection:
        first = _episode(connection, tmp_path, 1, size=100)
        _replaced(connection, tmp_path, 3, size=75, original_size=500)
        path = connection.scalar(select(library_items.c.rel_path).where(library_items.c.id == first))
        connection.execute(motion_keep_decisions.insert().values(
            library_item_id=first, prefix=SEASON, source_fingerprint=path, kept_at=NOW, reason_code="mixed",
        ))
        for status, prefix in (("queued", SEASON), ("running", SEASON), ("retry_backoff", title + "time/Season 1")):
            connection.execute(encode_jobs.insert().values(
                job_id=status, prefix=prefix, status=status, manifest_path="run.json", host_json="{}", created_at=NOW, updated_at=NOW,
            ))

    assert set_title_choice(config, title, True)["ok"]
    with open_db(config.paths.db_path) as connection:
        _episode(connection, tmp_path, 2, size=200)
        assert dict(connection.execute(select(encode_jobs.c.job_id, encode_jobs.c.status)).all()) == {
            "queued": "stopped", "running": "running", "retry_backoff": "retry_backoff",
        }
        assert not load_representative_candidate_rows(connection, config, title)[1]

    kept = item_payload(config, title, sound=lambda _: None)
    assert kept and kept["leave_as_is"]
    assert [file["stage"] for file in kept["files"]] == ["kept_original", "kept_original", "published"]
    assert set_title_choice(config, title, False)["ok"]
    restored = item_payload(config, title, sound=lambda _: None)
    assert restored and not restored["leave_as_is"]
    first_file, later_file, published = restored["files"]
    assert first_file["kept_reason"] == "mixed"
    assert later_file["stage"] != "kept_original"
    assert published["original_backup"]


def test_a_kept_show_does_not_block_original_registration_for_the_next_show(config: MediaforceConfig, tmp_path: Path) -> None:
    with open_db(config.paths.db_path) as connection:
        _episode(connection, tmp_path, 1, size=170)
        sibling = _episode(connection, tmp_path, 2, size=180)
        connection.execute(library_items.update().values(video_codec="h264"))
        connection.execute(library_items.update().where(library_items.c.id == sibling).values(rel_path="tv/Other/Season 1/e.mkv"))

    assert set_title_choice(config, "tv/Show", True)["ok"]
    with open_db(config.paths.db_path) as connection:
        assert queue_original_intake(connection, config, limit=1) > 0
        assert queue_original_intake(connection, config, limit=1) == 0
    assert set_title_choice(config, "tv/Show", False)["ok"]
    with open_db(config.paths.db_path) as connection:
        assert queue_original_intake(connection, config, limit=1) > 0


def test_a_library_job_keeps_its_other_title_when_one_show_is_left_alone(config: MediaforceConfig, tmp_path: Path) -> None:
    manifest = tmp_path / "run.json"
    with open_db(config.paths.db_path) as connection:
        chosen = _episode(connection, tmp_path, 1, size=110)
        other = _episode(connection, tmp_path, 2, size=120)
        connection.execute(library_items.update().where(library_items.c.id == other).values(rel_path="tv/Showtime/Season 1/e.mkv"))
        chosen_path = connection.scalar(select(library_items.c.rel_path).where(library_items.c.id == chosen))
        manifest.write_text(json.dumps({"items": [{"rel_path": chosen_path}, {"library_item_id": other}]}), encoding="utf-8")
        connection.execute(encode_jobs.insert().values(job_id="mixed", prefix="tv", status="retry_backoff", manifest_path=str(manifest),
                                                       item_count=2, host_json="{}", created_at=NOW, updated_at=NOW))

    assert set_title_choice(config, "tv/Show", True)["ok"]
    with open_db(config.paths.db_path) as connection:
        job = load_encode_job(connection, "mixed")
        assert job and (job["status"], job["manifest_indexes"], job["item_count"]) == ("retry_backoff", [1], 1)


@pytest.mark.parametrize(("title", "file"), [("movies/Concert", "movies/Concert/Feature.mkv"), ("movies/Concert.mkv", "movies/Concert.mkv")])
def test_movie_choice_excludes_its_sample_even_from_a_library_wide_job(
    config: MediaforceConfig, tmp_path: Path, title: str, file: str,
) -> None:
    with open_db(config.paths.db_path) as connection:
        item_id = _episode(connection, tmp_path, 1, size=120)
        connection.execute(library_items.update().where(library_items.c.id == item_id).values(
            rel_path=file, media_root="movies", file_name=Path(file).name, parent_dir=str(Path(file).parent),
        ))
        connection.execute(calibration_jobs.insert().values(
            prefix="movies", lane="sample", action="baseline", host_json="{}", policy_json="{}",
            sample_item_json=json.dumps({"rel_path": file}), created_at=NOW, updated_at=NOW,
        ), [{"job_id": "sample", "status": "queued"}, {"job_id": "finished-sample", "status": "pending_review"}])

    assert not set_title_choice(config, "movies", True)["ok"]
    assert set_title_choice(config, title, True)["ok"]
    facts = item_payload(config, title, sound=lambda _: None)
    assert facts and facts["leave_as_is"] and facts["files"][0]["stage"] == "kept_original"
    with open_db(config.paths.db_path) as connection:
        assert dict(connection.execute(select(calibration_jobs.c.job_id, calibration_jobs.c.status)).all()) == {
            "sample": "cancelled", "finished-sample": "pending_review",
        }
        assert sample_failures_in_a_row(connection, "movies", limit=3) == 0
        assert not load_representative_candidate_rows(connection, config, "movies")[1]
    assert set_title_choice(config, title, False)["ok"]
    with open_db(config.paths.db_path) as connection:
        assert [row["id"] for row in load_representative_candidate_rows(connection, config, title)[1]] == [item_id]


def test_a_failed_copy_that_could_not_be_made_again_says_why(config: MediaforceConfig, tmp_path: Path) -> None:
    validation = {
        "passed": False,
        "checks": [{"message": "picture matches the original", "passed": False}],
        "automatic_publish": {"state": "failed", "reason": "Couldn't make it again.", "blockers": ["original_unreachable"]},
    }
    with open_db(config.paths.db_path) as connection:
        item_id = _episode(connection, tmp_path, 1, size=900, status="encoded")
        connection.execute(staged_artifacts.insert().values(
            library_item_id=item_id, staging_path=str(tmp_path / "staging" / "1.mkv"), source_size_bytes=900,
            bytes_saved=800, validation_json=json.dumps(validation), updated_at=NOW,
        ))
        connection.commit()

    facts = item_payload(config, SEASON, sound=lambda _prefix: None)

    assert facts is not None
    [file] = facts["files"]
    assert (file["stage"], file["validation"]) == ("needs_you", "failed")
    assert file["wait_reason"] == {"code": "not_made_again", "blockers": ["original_unreachable"]}


@pytest.mark.parametrize("passed", [True, None, False])
@pytest.mark.parametrize("publish_state", ["failed", "unsafe", "waiting", None])
def test_a_passed_copy_with_stopped_publishing_waits_without_holding_other_files(
    config: MediaforceConfig, tmp_path: Path, publish_state: str | None, passed: bool | None,
) -> None:
    validation = {"passed": passed, "automatic_publish": {"state": publish_state, "error": "ValueError"}}
    with open_db(config.paths.db_path) as connection:
        item_id = _episode(connection, tmp_path, 1, size=900, status="validated")
        _replaced(connection, tmp_path, 2, size=100, original_size=700)
        _episode(connection, tmp_path, 3, size=900)
        connection.execute(staged_artifacts.insert().values(
            library_item_id=item_id, staging_path=str(tmp_path / "staging" / "1.mkv"), source_size_bytes=900,
            bytes_saved=800, validation_json=json.dumps(validation), updated_at=NOW,
        ))
        connection.commit()

    facts = item_payload(config, SEASON, sound=lambda _prefix: None)

    assert facts is not None
    stopped, published, untouched = facts["files"]
    if passed is False:
        assert stopped["stage"] == "needs_you"
        assert stopped["wait_reason"] == {"code": "check_failed"}
    elif publish_state in {"failed", "unsafe"}:
        assert stopped["stage"] == "needs_you"
        assert stopped["wait_reason"] == {"code": f"publish_{publish_state}"}
    else:
        assert stopped["stage"] == "checking"
        assert stopped["wait_reason"] is None
    assert stopped["validation"] == ("failed" if passed is False else None)
    assert published["stage"] == "published"
    assert untouched["stage"] == "held"


def test_a_deleted_backup_leaves_nothing_to_compare(config: MediaforceConfig, tmp_path: Path) -> None:
    with open_db(config.paths.db_path) as connection:
        replaced = _replaced(connection, tmp_path, 1, size=100, original_size=700)
        connection.execute(item_events.insert().values(
            library_item_id=replaced, created_at=NOW, event_type="originals_removed_confirmed", details_json="{}",
        ))
        connection.commit()

    facts = item_payload(config, SEASON, sound=lambda _prefix: None)

    assert facts is not None
    assert facts["files"][0]["original_backup"] is False


def test_a_folder_with_no_files_is_not_found(config: MediaforceConfig) -> None:
    with open_db(config.paths.db_path):
        pass

    assert item_payload(config, SEASON, sound=lambda _prefix: None) is None


def test_the_player_reads_each_side_from_where_it_is(config: MediaforceConfig, tmp_path: Path) -> None:
    with open_db(config.paths.db_path) as connection:
        replaced = _replaced(connection, tmp_path, 1, size=100, original_size=700)
        untouched = _episode(connection, tmp_path, 2, size=900)
        connection.commit()

    compressed = player_source(config, replaced, "compressed")
    original = player_source(config, replaced, "original")
    as_it_is = player_source(config, untouched, "original")

    assert compressed is not None and compressed.read_bytes() == b"N" * 100
    assert original is not None and original.read_bytes() == b"O" * 700
    assert as_it_is is not None and as_it_is.read_bytes() == b"N" * 900
    assert player_source(config, untouched, "compressed") is None
    assert player_source(config, replaced, "sideways") is None


def _held(connection: DBClient, root: Path, number: int, *, held_copy: Path) -> int:
    item_id = _episode(connection, root, number, size=900, status="validated")
    held_copy.parent.mkdir(parents=True, exist_ok=True)
    held_copy.write_bytes(b"H" * 40)
    validation = {
        "passed": False, "size_prediction": {"held": True},
        "checks": [{"passed": False, "message": FAR_BELOW_PREDICTION_CHECK}],
    }
    connection.execute(staged_artifacts.insert().values(
        library_item_id=item_id, staging_path=str(held_copy), staging_size_bytes=40, source_size_bytes=900,
        bytes_saved=860, validation_json=json.dumps(validation), updated_at=NOW,
    ))
    return item_id


def test_a_size_held_file_plays_its_held_copy_against_the_file_as_it_is(config: MediaforceConfig, tmp_path: Path) -> None:
    with open_db(config.paths.db_path) as connection:
        held = _held(connection, tmp_path, 1, held_copy=tmp_path / "staging" / SEASON / "Show.S01E01.mkv")
        connection.commit()

    compressed = player_source(config, held, "compressed")
    original = player_source(config, held, "original")
    facts = item_payload(config, SEASON, sound=lambda _prefix: None)

    assert compressed is not None and compressed.read_bytes() == b"H" * 40
    assert original is not None and original.read_bytes() == b"N" * 900
    assert facts is not None
    assert facts["files"][0]["held_copy"] == {"bytes": 40, "present": True}


@pytest.mark.parametrize(("error", "reason"), [(errno.ETIMEDOUT, "storage"), (errno.EACCES, "permission")])
def test_player_waits_when_a_held_copy_cannot_be_checked(
        config: MediaforceConfig, tmp_path: Path, error: int, reason: str,
) -> None:
    path = tmp_path / "staging" / SEASON / "episode.mkv"
    with open_db(config.paths.db_path) as connection:
        item = _held(connection, tmp_path, 1, held_copy=path)
    with storage_outage(path, error=error):
        assert player_source(config, item, "compressed") is None
        facts = item_payload(config, SEASON, sound=lambda _prefix: None)
    assert facts is not None
    assert reason in facts["files"][0]["held_copy"]["waiting_reason"].lower()
    assert player_source(config, item, "compressed") == path


def test_a_held_copy_that_is_gone_is_refused_and_said(config: MediaforceConfig, tmp_path: Path) -> None:
    held_copy = tmp_path / "staging" / SEASON / "Show.S01E01.mkv"
    with open_db(config.paths.db_path) as connection:
        held = _held(connection, tmp_path, 1, held_copy=held_copy)
        connection.commit()
    held_copy.unlink()

    facts = item_payload(config, SEASON, sound=lambda _prefix: None)

    assert player_source(config, held, "compressed") is None
    assert facts is not None
    assert facts["files"][0]["held_copy"] == {"bytes": 40, "present": False}


def test_a_held_copy_outside_every_staging_root_is_never_served(config: MediaforceConfig, tmp_path: Path) -> None:
    with open_db(config.paths.db_path) as connection:
        held = _held(connection, tmp_path, 1, held_copy=tmp_path / "elsewhere" / "Show.S01E01.mkv")
        connection.commit()
    (tmp_path / "staging").mkdir(exist_ok=True)

    assert player_source(config, held, "compressed") is None
    assert player_source(config, held, "original") is not None


def test_a_whole_show_lists_every_season_in_order(config: MediaforceConfig, tmp_path: Path) -> None:
    with open_db(config.paths.db_path) as connection:
        second = _episode(connection, tmp_path, 1, size=10)
        connection.execute(library_items.update().where(library_items.c.id == second).values(
            rel_path="tv/Show/Season 2/Show.S02E01.mkv", parent_dir="tv/Show/Season 2"))
        first = _episode(connection, tmp_path, 3, size=10)
        connection.commit()

    facts = item_payload(config, "tv/Show", sound=lambda _prefix: None)

    assert facts is not None
    assert (facts["kind"], facts["show"], facts["show_prefix"], facts["season"]) == ("tv_series", "Show", "tv/Show", None)
    assert [(row["library_item_id"], row["season"], row["episode"]) for row in facts["files"]] == [(first, 1, 3), (second, 2, 1)]
