import asyncio
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any, Self

from unittest.mock import patch

import pytest
from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import Response
from sqlalchemy import select, update
from test_content_kinds import _admit_historical_original
from test_movie_workflow import _mixed_cadence_summary
from mediaforce.encoding.cadence import reclassify_cadence_summary
from test_web_route_security import _get_response, _json_request, _route_endpoint

from mediaforce.core.config import MediaforceConfig, load_config
from mediaforce.tuning.compression_intent import CompressionIntentV1
from mediaforce.ops import engine_actions, engine_runtime
from mediaforce.web import app as web_app
from mediaforce.web.app import create_app
from mediaforce.core.db import DBClient, open_db
from mediaforce.core.db_tables import calibration_jobs, evidence_queue_state, encode_jobs, item_events, library_item_evidence_state, library_items, \
    motion_keep_decisions, staged_artifacts
from mediaforce.encoding.fingerprint import MEDIA_FINGERPRINT_EVIDENCE_KIND
from mediaforce.encoding.encode_queue import DEFAULT_QUEUE_NAME, save_queue_state
from mediaforce.library.media_scopes import catalog_media_names
from mediaforce.library.movie_workflow import infer_edition_label
from mediaforce.library.background_work import background_work_is_paused, set_background_work_paused
from mediaforce.library.evidence_hosts import ControllerDigestWindow
from mediaforce.library.evidence_queue import evidence_queue_summary
from mediaforce.library.replacement_state import record_movie_search, record_replacement, requested_movie_folders
from mediaforce.hosts import host_status
from mediaforce.tuning.samples import SAMPLE_REMAKE_LIMIT, samples_to_remake
from mediaforce.library.page_state import library_file_sample_cards
from mediaforce.web.runtime.app_window import app_window_payload, space_saved_facts, tv_title_facts
from mediaforce.hosts.host_runtime import running_encode_jobs_for_hosts
from mediaforce.encoding.encode_scheduler import format_eta_seconds

LIBRARY_TYPES = {"tv": "tv", "movies": "movie", "other": "other"}
READY_STORAGE = {"mounts": [{"mount_point": "/Volumes/media", "status": "ready", "last_failure_kind": None}]}
NOW = "2026-10-24T12:00:00+00:00"


def _detail(app: FastAPI, kind: str) -> Callable[[str], Response]:
    endpoint = _route_endpoint(app, "/api/app/facts/{kind}/{prefix:path}", "GET")

    def read(prefix: str) -> Response:
        result = asyncio.run(endpoint(kind, prefix, Request({"type": "http", "method": "GET"})))
        assert result.status_code == 200, result.body
        return result

    return read


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[DBClient]:
    with open_db(tmp_path / "library.sqlite3") as db:
        yield db


def _item(connection: DBClient, rel_path: str, *, size: int = 1000, status: str = "discovered", missing: bool = False) -> int:
    result = connection.execute(
        library_items.insert().values(
            source_path=f"/media/{rel_path}",
            rel_path=rel_path,
            media_root=rel_path.split("/")[0],
            parent_dir=str(Path(rel_path).parent),
            file_name=Path(rel_path).name,
            container=".mkv",
            video_codec="h264",
            size_bytes=size,
            mtime_ns=1,
            fingerprint=f"fp-{rel_path}",
            audio_summary_json="[]",
            subtitle_summary_json="[]",
            status=status,
            missing_since=NOW if missing else None,
            last_scan_id="scan-1",
            discovered_at=NOW,
            last_seen_at=NOW,
            updated_at=NOW,
        )
    )
    connection.commit()
    return int(result.inserted_primary_key[0])


def _replaced(connection: DBClient, rel_path: str, *, saved: int, at: str, original_size: int = 5000) -> int:
    item_id = _item(connection, rel_path, size=original_size - saved, status="promoted")
    connection.execute(
        staged_artifacts.insert().values(
            library_item_id=item_id,
            staging_path=f"/staging/{rel_path}",
            source_size_bytes=original_size,
            bytes_saved=saved,
            promoted_at=at,
            archived_source_path=f"/media/transcode/_replaced/{rel_path}",
            updated_at=at,
        )
    )
    connection.commit()
    return item_id


def _event(connection: DBClient, item_id: int, event_type: str, at: str) -> None:
    connection.execute(
        item_events.insert().values(library_item_id=item_id, created_at=at, event_type=event_type, details_json="{}")
    )
    connection.commit()


def _encode_job(connection: DBClient, prefix: str, *, status: str = "completed", host_key: str = "") -> None:
    connection.execute(
        encode_jobs.insert().values(
            job_id=f"job-{prefix}-{status}",
            prefix=prefix,
            status=status,
            manifest_path="/runs/manifest.json",
            host_json=json.dumps({"key": host_key}),
            created_at=NOW,
            updated_at=NOW,
        )
    )
    connection.commit()


def _computer(key: str, **fields: Any) -> dict[str, Any]:
    return {
        "key": key, "label": key, "message": "", "available": True, "capabilities": ["encode_queue"],
        "active_encode_count": 0, "active_flag": "active", "schedule_open": True, "queue_active": True, **fields,
    }


def _keep_original(
        connection: DBClient, item_id: int, rel_path: str, *, source_fingerprint: str | None = None, at: str = NOW,
) -> None:
    connection.execute(
        motion_keep_decisions.insert().values(
            library_item_id=item_id, source_fingerprint=source_fingerprint or f"fp-{rel_path}", reason_code="mixed",
            prefix=str(Path(rel_path).parent), kept_at=at,
        )
    )
    connection.commit()


def _payload(
        connection: DBClient,
        *,
        cards: list[dict[str, Any]] | None = None,
        computers: list[dict[str, Any]] | None = None,
        storage_admits_work: bool = True,
        library: bool = False,
) -> dict[str, Any]:
    return app_window_payload(
        connection,
        library_types=LIBRARY_TYPES,
        season_cards=cards or [],
        computers=computers or [],
        controller_storage=READY_STORAGE,
        storage_admits_work=storage_admits_work,
        observed_at=datetime(2026, 10, 24, 12, tzinfo=UTC), library=library,
    )


def test_library_totals_count_present_files_and_bytes_still_original(connection: DBClient) -> None:
    _item(connection, "tv/House/Season 1/e1.mkv", size=300)
    _item(connection, "tv/House/Season 2/e1.mkv", size=200)
    _item(connection, "tv/Psych/Season 1/e1.mkv", size=100, missing=True)
    _replaced(connection, "tv/House/Season 2/e2.mkv", saved=4000, at=NOW)
    _item(connection, "movies/Heat (1995)/Heat.mkv", size=50)
    _item(connection, "other/Concert/part1.mkv", size=7)

    library = _payload(connection, library=True)["library"]

    assert library["tv"] == {
        "show_count": 1, "season_count": 2, "episode_count": 3, "total_bytes": 1500, "original_bytes": 500,
    }
    assert library["movies"] == {"title_count": 1, "total_bytes": 50, "original_bytes": 50}
    assert library["other"] == {"item_count": 1, "total_bytes": 7, "original_bytes": 7}


def test_ring_includes_original_and_published_files_without_the_library_lists(connection: DBClient) -> None:
    _item(connection, "tv/House/Season 2/original.mkv", size=250)
    _replaced(connection, "tv/House/Season 2/replaced.mkv", saved=4000, at=NOW)
    _item(connection, "tv/House/pilot.mkv", size=50)
    _item(connection, "tv/House/missing.mkv", missing=True)
    _replaced(connection, "movies/Heat/Heat.mkv", saved=3500, at=NOW)
    _item(connection, "other/Concert/part.mkv", size=100)
    path = "movies/Unchanged/film.mkv"
    _keep_original(connection, _item(connection, path), path, at=NOW)

    folders = space_saved_facts(connection, LIBRARY_TYPES, datetime(2026, 10, 24, 12, tzinfo=UTC))["space_saved"]["history"]["ring_folders"]
    assert folders == {
        "tv/House/Season 2": {"bytes": 1250, "show": "tv/House", "name": "Season 2", "finished": False},
        "tv/House": {"bytes": 50, "show": "tv/House", "name": "Files outside seasons", "finished": False},
        "movies/Heat": {"bytes": 1500, "show": None, "name": "Heat", "finished": True},
        "movies/Unchanged": {"bytes": 1000, "show": None, "name": "Unchanged", "finished": False},
    }


def test_tv_shows_list_every_show_the_sidebar_counts(connection: DBClient) -> None:
    _item(connection, "tv/ER/Season 1/e1.mkv", size=1000)
    _replaced(connection, "tv/House/Season 1/e1.mkv", saved=4000, at=NOW)
    _item(connection, "tv/Psych/Season 1/e1.mkv", size=70)
    _item(connection, "tv/ER/pilot.mkv", size=300)
    _item(connection, "tv/Cosmos/e1.mkv", size=200)
    _item(connection, "tv/Cosmos/e2.mkv", size=250)
    _item(connection, "tv/Cosmos/e3.mkv", size=50, missing=True)
    _item(connection, "movies/Heat (1995)/Heat.mkv", size=50)
    cards = [{"prefix": "tv/ER/Season 1", "item_count": 1, "total_size_bytes": 1000, "projected_reclaim_bytes": 600}]

    shows = {show["show"]: show for show in tv_title_facts(connection, library_types=LIBRARY_TYPES, season_cards=cards)["shows"]}

    assert shows["ER"]["loose_files"] == {"state": "not_in_season_folder", "episode_count": 1, "bytes": 300}
    assert (shows["ER"]["season_count"], shows["ER"]["episode_count"], shows["ER"]["bytes"]) == (1, 2, 1300)
    assert shows["Cosmos"]["loose_files"] == {"state": "not_in_season_folder", "episode_count": 2, "bytes": 450}
    assert (shows["Cosmos"]["season_count"], shows["Cosmos"]["seasons"], shows["Cosmos"]["show_prefix"]) == (0, [], "tv/Cosmos")
    # Seasons with nothing left to compress have no season card, but their shows are still listed.
    house, psych = shows["House"]["seasons"], shows["Psych"]["seasons"]
    assert [(season["state"], season["episode_count"], season["bytes"]) for season in house] == [("finished", 1, 1000)]
    assert [(season["state"], season["episode_count"], season["bytes"]) for season in psych] == [("no_work", 1, 70)]
    assert shows["ER"]["seasons"][0]["state"] is None
    sidebar = _payload(connection, cards=cards, library=True)["library"]["tv"]
    assert len(shows) == sidebar["show_count"]
    assert sum(show["episode_count"] for show in shows.values()) == sidebar["episode_count"]


def test_season_is_finished_only_when_every_file_is_replaced_or_kept(connection: DBClient) -> None:
    _replaced(connection, "tv/Futurama/Season 3/e1.mkv", saved=100, at="2026-10-22T01:00:00+00:00")
    _replaced(connection, "tv/Futurama/Season 3/e2.mkv", saved=200, at="2026-10-22T02:00:00+00:00")
    kept_path = "tv/Futurama/Season 3/e3.mkv"
    _keep_original(connection, _item(connection, kept_path), kept_path, at="2026-10-21T00:00:00+00:00")
    _replaced(connection, "tv/Futurama/Season 5/e1.mkv", saved=50, at=NOW)
    lapsed_path = "tv/Futurama/Season 5/e2.mkv"
    _keep_original(connection, _item(connection, lapsed_path), lapsed_path, source_fingerprint="an older source")
    missing_path = "tv/Futurama/Season 6/e1.mkv"
    _keep_original(connection, _item(connection, missing_path, missing=True), missing_path)
    _replaced(connection, "tv/Futurama/Season 4/e1.mkv", saved=999, at="2026-10-23T00:00:00+00:00")
    _item(connection, "tv/Futurama/Season 4/e2.mkv")

    payload = _payload(connection)

    [finished] = payload["recently_finished_seasons"]
    assert (finished["prefix"], finished["season"], finished["episode_count"]) == ("tv/Futurama/Season 3", 3, 2)
    assert finished["bytes_saved"] == 300
    assert space_saved_facts(connection, LIBRARY_TYPES, datetime(2026, 10, 24, 12, tzinfo=UTC))["space_saved"]["history"]["published_sizes"][finished["prefix"]]["finished_season"]
    assert finished["kept_original_count"] == 1
    assert finished["finished_at"] == "2026-10-22T02:00:00+00:00"
    assert {key: value for key, value in payload["space_saved"].items() if key != "history"} == {"bytes": 1349, "item_count": 4, "episode_count": 4, "season_count": 1}
    assert payload["kept_original"]["kept_item_count"] == 1
    assert payload["kept_original"]["kept"] == [
        {**_identity("tv/Futurama/Season 3"), "reason": "motion_mixed", "item_count": 1},
    ]


def test_season_kept_entirely_original_is_finished_without_counting_as_space_saved(connection: DBClient) -> None:
    _replaced(connection, "tv/Lucifer/Season 1/e1.mkv", saved=700, at="2026-10-20T00:00:00+00:00")
    for episode, at in (("e1", "2026-10-23T01:00:00+00:00"), ("e2", "2026-10-23T03:00:00+00:00")):
        path = f"tv/Lucifer/Season 2/{episode}.mkv"
        _keep_original(connection, _item(connection, path), path, at=at)
    unsettled_path = "tv/Lucifer/Season 3/e1.mkv"
    _keep_original(connection, _item(connection, unsettled_path), unsettled_path, at=NOW)
    _item(connection, "tv/Lucifer/Season 3/e2.mkv")

    payload = _payload(connection)

    assert [season["prefix"] for season in payload["recently_finished_seasons"]] == [
        "tv/Lucifer/Season 2", "tv/Lucifer/Season 1",
    ]
    assert not space_saved_facts(connection, LIBRARY_TYPES, datetime(2026, 10, 24, 12, tzinfo=UTC))["space_saved"]["history"]["ring_folders"]["tv/Lucifer/Season 2"]["finished"]
    kept_season = payload["recently_finished_seasons"][0]
    assert (kept_season["episode_count"], kept_season["kept_original_count"], kept_season["bytes_saved"]) == (0, 2, 0)
    assert kept_season["finished_at"] == "2026-10-23T03:00:00+00:00"
    assert {key: value for key, value in payload["space_saved"].items() if key != "history"} == {"bytes": 700, "item_count": 1, "episode_count": 1, "season_count": 1}


def test_weekly_savings_and_title_sizes_include_only_published_files(connection: DBClient) -> None:
    _replaced(connection, "tv/House/Season 1/a.mkv", saved=4000, at="2026-10-11T23:59:00Z")
    original_size = 5000
    _replaced(connection, "tv/House/Season 2/b.mkv", saved=3000, original_size=original_size, at="2026-10-12T00:00:00Z")
    _replaced(connection, "movies/Heat/Heat.mkv", saved=3500, at=NOW)
    _item(connection, "tv/House/Season 2/c.mkv", size=10000)

    restored = _replaced(connection, "tv/House/Season 2/restored.mkv", saved=1000, at=NOW)
    connection.execute(update(library_items).where(library_items.c.id == restored).values(status="discovered"))
    _replaced(connection, "tv/Old/Season 3/x.mkv", saved=1000, at="2026-04-04T10:00:00Z")
    history = space_saved_facts(connection, LIBRARY_TYPES, datetime(2026, 10, 24, 12, tzinfo=UTC))["space_saved"]["history"]
    assert history["published_sizes"]["tv/House/Season 2"] == {"saved": 3000, "compressed_before": original_size, "finished_season": False}
    assert history["published_sizes"]["movies/Heat"] == {"saved": 3500, "compressed_before": 5000, "finished_season": False}
    weeks = {week["start"]: week["bytes"] for week in history["weeks"]}
    assert weeks["2026-03-30"] == 1000
    assert weeks["2026-10-05"] == 4000
    assert weeks["2026-10-12"] == 3000
    assert history["wins"][0] == {"prefix": "tv/House", "title": "House", "media_type": "tv",
                                  "before": 10000, "after": 3000}


def _identity(prefix: str) -> dict[str, Any]:
    show_prefix, season_folder = prefix.rsplit("/", 1)
    return {
        "prefix": prefix, "show_prefix": show_prefix, "show": show_prefix.split("/")[1],
        "season_folder": season_folder, "season": int(season_folder.split()[-1]),
    }


def test_biggest_not_started_keeps_approved_and_queued_shows_until_a_file_is_compressed(connection: DBClient) -> None:
    _item(connection, "tv/ER/Season 1/e1.mkv", size=900)
    _item(connection, "tv/ER/Season 2/e1.mkv", size=900)
    _item(connection, "tv/Psych/Season 1/e1.mkv", size=500)
    _item(connection, "tv/House/Season 1/e1.mkv", size=5000)
    _encode_job(connection, "tv/House/Season 1", status="queued")
    _item(connection, "tv/Lucifer/Season 1/e1.mkv", size=4000)
    _replaced(connection, "tv/Lucifer/Season 2/e1.mkv", saved=10, at=NOW)
    reviewed = _item(connection, "tv/Monk/Season 1/e1.mkv", size=3000, status="validated")
    connection.execute(item_events.insert().values(library_item_id=reviewed, created_at=NOW, event_type="encoding_completed",
                                                  details_json=json.dumps({"encode_origin": "calibration"})))
    retried = _item(connection, "tv/Retry/Season 2/e1.mkv", missing=True)
    _event(connection, retried, "encoding_completed", NOW)
    _item(connection, "tv/Retry/Season 1/e1.mkv", size=8000)
    kept = "tv/ER/Season 1/e2.mkv"
    _keep_original(connection, _item(connection, kept, size=100), kept)
    kept_only = "tv/Original/Season 1/e1.mkv"
    _keep_original(connection, _item(connection, kept_only), kept_only)
    _item(connection, "tv/Loose/pilot.mkv", size=8000)
    cards = [
        {"prefix": "tv/Psych/Season 1", "page_state": {
            "key": "ready_to_compare", "primary_action": "review_sample", "needs_you": True,
        }},
        {"prefix": "tv/Monk/Season 1", "page_state": {"key": "ready_to_make", "primary_action": "queue_encode"}},
    ]

    biggest = _payload(connection, cards=cards, library=True)["biggest_not_started"]

    assert [show["show"] for show in biggest] == ["House", "Monk", "ER", "Psych"]
    assert biggest[2] == {
        "show_prefix": "tv/ER", "show": "ER", "media_type": "tv", "bytes": 1900, "episode_count": 3, "season_count": 2,
        "waiting_sample_prefix": None,
    }
    assert biggest[3]["waiting_sample_prefix"] == "tv/Psych/Season 1"


def test_samples_split_into_waiting_on_owner_and_approved_not_started(connection: DBClient) -> None:
    cards = [
        {"prefix": "tv/A/Season 1", "page_state": {"key": "needs_help", "recovery_kind": "test",
                                                      "primary_action": "make_sample", "failure": "missing_clips",
                                                      "needs_you": True}},
        {"prefix": "tv/B/Season 2", "page_state": {
            "key": "ready_to_compare", "primary_action": "review_sample", "needs_you": True,
        }},
        {"prefix": "tv/C/Season 1", "page_state": {"key": "ready_to_make", "primary_action": "queue_encode"}},
        {"prefix": "tv/D/Season 1", "page_state": {"key": "needs_help", "recovery_kind": "files"}},
        {"prefix": "tv/E/Season 1", "page_state": {"key": "needs_test", "primary_action": "make_sample"}},
    ]

    samples = _payload(connection, cards=cards)["samples"]

    assert [(sample["prefix"], sample["state"], sample["action"]) for sample in samples["waiting_on_you"]] == [
        ("tv/B/Season 2", "ready_to_compare", "review_sample"),
        ("tv/A/Season 1", "needs_help", "make_sample"),
    ]
    assert samples["waiting_on_you"][1]["failure"] == "missing_clips"
    assert [sample["prefix"] for sample in _payload(connection, cards=cards, library=True)["approved_not_started"]] == ["tv/C/Season 1"]


def test_computer_states_are_codes(connection: DBClient) -> None:
    computers = [
        _computer("studio", active_encode_count=1, active_flag="busy"),
        _computer("mbp"),
        _computer("night", schedule_open=False, active_flag="idle"),
        _computer("off", schedule_open=False, schedule_profile="never"),
        _computer("cooling", active_flag="cooldown"),
        _computer("sampler", capabilities=["sample_calibration"]),
        _computer("mini", available=False, check_failure="password_needed"),
        _computer("server", available=False, missing_mounts=["/Volumes/media"]),
        _computer("odd", available=False),
        _computer("staging", controller_storage_issue="Controller storage needs a fresh check.", queue_active=False),
        _computer("refused", queue_active=False),
        _computer("new", available=False, message=host_status._HOST_STATUS_PENDING_MESSAGE),
    ]

    states = [(computer["key"], computer["state"]) for computer in _payload(connection, computers=computers)["computers"]]

    assert states == [
        ("studio", "busy"), ("mbp", "ready"), ("night", "outside_schedule"), ("off", "schedule_disabled"), ("cooling", "cooling_down"),
        ("sampler", "not_encoding"), ("mini", "password_needed"), ("server", "storage_unreachable"),
        ("odd", "not_ready"), ("staging", "storage_unreachable"), ("refused", "not_ready"), ("new", "checking"),
    ]


def test_ready_computer_says_when_its_window_is_too_short_for_every_waiting_file(
        connection: DBClient, tmp_path: Path,
) -> None:
    _encode_job(connection, "tv/A/Season 1", status="queued")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"items": [{"rel_path": "tv/A/Season 1/episode.mkv", "duration_seconds": 3600}]}))
    connection.execute(encode_jobs.update().values(manifest_path=str(manifest)))
    connection.commit()

    computers = _payload(connection, computers=[
        _computer("short", schedule_closes_at="2026-10-24T14:00:00+00:00"),
        _computer("long", schedule_closes_at="2026-10-25T06:00:00+00:00"),
    ])["computers"]

    assert [(computer["key"], computer["state"]) for computer in computers] == [
        ("short", "too_little_time"), ("long", "ready"),
    ]


def test_computer_attention_excludes_cooldown_but_includes_actionable_states_and_reasons(connection: DBClient) -> None:
    computers = _payload(connection, computers=[
        _computer("cooling", active_flag="cooldown"),
        _computer("away", available=False, recovery={"absence_state": "away"}),
        _computer("reconnecting", available=False, recovery={"status": "retrying"}, storage_recovery_available=True),
        _computer("outside", schedule_open=False),
        _computer("storage", available=False, missing_mounts=["/Volumes/media"]),
        _computer("python", available=False, check_failure="python_missing"),
        _computer("address", available=False, check_failure="no_address"),
        _computer("password", available=False, check_failure="password_needed"),
        _computer("recovery", available=False, recovery={"status": "action_required", "reason": "Sign in again"}),
    ])["computers"]

    assert [(computer["key"], computer["needs_you"]) for computer in computers] == [
        ("cooling", False), ("away", False), ("reconnecting", False), ("outside", False), ("storage", False),
        ("python", True), ("address", True), ("password", True), ("recovery", True),
    ]


@pytest.mark.parametrize(
    "paused,storage_admits_work,queued,computer_fields,expected_state,expected_reasons",
    [
        (False, True, False, {}, "idle", []),
        (True, True, False, {}, "paused", []),
        (False, False, False, {}, "stopped", ["storage_unavailable"]),
        (True, False, False, {}, "paused", ["storage_unavailable"]),
        (False, True, True, {"schedule_open": False}, "stopped", ["no_computer_ready"]),
        (False, True, False, {"schedule_open": False}, "idle", []),
        (False, True, True, {"controller_storage_issue": "Storage needs a check.", "queue_active": False}, "stopped",
         ["no_computer_ready"]),
    ],
)
def test_work_says_whether_it_is_paused_and_why_it_stopped(
        connection: DBClient, paused: bool, storage_admits_work: bool, queued: bool, computer_fields: dict[str, Any],
        expected_state: str, expected_reasons: list[str],
) -> None:
    save_queue_state(connection, {"queue_name": DEFAULT_QUEUE_NAME, "is_paused": paused, "updated_at": NOW})
    connection.commit()
    if queued:
        _encode_job(connection, "tv/A/Season 1", status="queued")

    work = _payload(
        connection, computers=[_computer("mbp", **computer_fields)], storage_admits_work=storage_admits_work,
    )["work"]

    assert (work["state"], work["paused_by_owner"], work["stop_reasons"]) == (expected_state, paused, expected_reasons)


def test_saved_background_pause_is_visible_and_preserved_by_native_reads(connection: DBClient) -> None:
    set_background_work_paused(connection, is_paused=True)
    connection.commit()

    for _ in range(2):
        work = _payload(connection)["work"]
        assert work["state"] == "paused"
        assert work["paused_by_owner"] is True
        assert background_work_is_paused(connection)


def test_paused_checks_name_the_waiting_season_without_changing_encode_state(connection: DBClient) -> None:
    _encode_job(connection, "tv/C/Season 1", status="running", host_key="mbp")
    rows = {
        "tv/A/Season 1/e1.mkv": ("queued", 0),
        "tv/B/Season 1/e1.mkv": ("failed", 3),
        "tv/B/Season 1/e2.mkv": ("cancelled", 2),
    }
    for rel_path, (status, attempts) in rows.items():
        connection.execute(
            library_item_evidence_state.insert().values(
                library_item_id=_item(connection, rel_path), evidence_kind=MEDIA_FINGERPRINT_EVIDENCE_KIND,
                state="analysis_required", policy_hash="policy", work_batch_id="batch-1", work_status=status,
                attempt_count=attempts, updated_at=NOW,
            )
        )
    baseline = _payload(connection, computers=[_computer("mbp")])["work"]
    connection.execute(
        evidence_queue_state.insert().values(
            queue_name="evidence", batch_id="batch-1", status="paused", evidence_kinds_json='["media_fingerprint"]',
            is_paused=1, cancel_requested=0, item_count=len(rows), updated_at=NOW,
        )
    )
    connection.commit()

    def saved_rows() -> list[tuple[Any, ...]]:
        return [tuple(row) for row in connection.execute(
            select(library_item_evidence_state.c.work_status, library_item_evidence_state.c.attempt_count)
            .order_by(library_item_evidence_state.c.library_item_id)
        )]

    for _ in range(2):
        work = _payload(connection, computers=[_computer("mbp")])["work"]
        assert [season["prefix"] for season in work["paused_check_seasons"]] == ["tv/A/Season 1"]
        assert (work["state"], work["paused_by_owner"], work["stop_reasons"], work["running_count"]) == (
            baseline["state"], False, baseline["stop_reasons"], baseline["running_count"],
        )
        assert evidence_queue_summary(connection)["is_paused"] is True
        assert saved_rows() == list(rows.values())

    connection.execute(update(library_item_evidence_state).where(
        library_item_evidence_state.c.work_status == "queued").values(work_status="failed"))
    connection.commit()
    assert _payload(connection)["work"]["paused_check_seasons"] == []


def test_work_names_each_season_being_compressed_once(connection: DBClient) -> None:
    _encode_job(connection, "tv/A/Season 2", status="running", host_key="mbp")
    _encode_job(connection, "tv/B/Season 1", status="queued")
    connection.execute(
        encode_jobs.insert().values(
            job_id="job-shard", prefix="tv/A/Season 2", job_kind="shard", status="running", host_json="{}",
            manifest_path="/runs/manifest.json", created_at=NOW, updated_at=NOW,
        )
    )
    connection.commit()

    work = _payload(connection, computers=[_computer("mbp")])["work"]

    assert [(season["show"], season["season"]) for season in work["running_seasons"]] == [("A", 2)]


def test_original_backups_leave_out_originals_already_removed(connection: DBClient) -> None:
    _replaced(connection, "tv/A/Season 1/e1.mkv", saved=1, at=NOW, original_size=700)
    removed = _replaced(connection, "tv/A/Season 1/e2.mkv", saved=1, at=NOW, original_size=900)
    _event(connection, removed, "originals_removed_confirmed", NOW)

    assert _payload(connection)["original_backups"] == {"count": 1, "bytes": 700}


def test_events_newest_first_with_last_change(connection: DBClient) -> None:
    item_id = _replaced(connection, "tv/A/Season 1/e1.mkv", saved=42, at=NOW)
    _event(connection, item_id, "encoding_completed", "2026-10-24T01:00:00+00:00")
    _event(connection, item_id, "automatic_publish_waiting", "2026-10-24T02:00:00+00:00")
    _event(connection, item_id, "promotion_completed", "2026-10-24T03:00:00+00:00")

    payload = _payload(connection)

    assert [(event["kind"], event["bytes_saved"]) for event in _payload(connection, library=True)["events"]] == [
        ("promotion_completed", 42), ("encoding_completed", None),
    ]
    assert payload["last_change"] == _payload(connection, library=True)["events"][0]
    assert payload["last_change"]["season"]["prefix"] == "tv/A/Season 1"


def test_held_seasons_carry_their_reason_codes(connection: DBClient) -> None:
    cards = [
        {"prefix": "tv/Pitt/Season 2", "page_state": {"key": "needs_test"},
         "lifecycle": {"seasons": [{"hold_reasons": [{"code": "current_season"}, {"code": "recent_acquisition"}]}]}},
        {"prefix": "tv/Expanse/Season 1", "page_state": {"key": "motion_held"}, "lifecycle": {"seasons": []}},
        {"prefix": "tv/Monk/Season 1", "page_state": {"key": "needs_test"}, "lifecycle": None},
    ]

    held = _payload(connection, cards=cards)["kept_original"]["held"]

    assert [(season["prefix"], season["reasons"]) for season in held] == [
        ("tv/Pitt/Season 2", ["current_season", "recent_acquisition"]),
        ("tv/Expanse/Season 1", ["motion_pattern"]),
    ]


@pytest.mark.parametrize("absence,state,expected", [
    ("away", "retrying", "away"),
    ("reconnecting", "retrying", "reconnecting"),
    ("unreachable_long", "retrying", "unreachable_long"),
    (None, "action_required", "recovery_required"),
    (None, "retrying", "reconnecting"),
])
def test_computer_recovery_state_reaches_native_app(
        connection: DBClient, absence: str | None, state: str, expected: str,
) -> None:
    row = _computer("worker", available=False, storage_recovery_available=True, recovery={
        "status": state, "absence_state": absence, "reason": "Storage check needs help",
    })
    [computer] = _payload(connection, computers=[row])["computers"]
    assert computer["state"] == expected
    assert computer["attention_reason"] == (row["recovery"]["reason"] if state == "action_required" else None)


@pytest.mark.parametrize("available,reconnectable,issues,expected", [
    (False, False, ["Encoder missing"], "not_ready"),
    (False, True, [], "reconnecting"),
    (True, False, [], "ready"),
])
def test_computer_only_claims_reconnection_when_its_storage_can_be_reconnected(
        connection: DBClient, available: bool, reconnectable: bool, issues: list[str], expected: str,
) -> None:
    row = _computer("worker", available=available, issues=issues, storage_recovery_available=reconnectable,
                    recovery={"status": "retrying", "reason": "Stored earlier problem"})
    [computer] = _payload(connection, computers=[row])["computers"]
    assert computer["state"] == expected
    assert computer["attention_reason"] is None
    row["available"] = True
    row["recovery"]["status"] = "action_required"
    [computer] = _payload(connection, computers=[row])["computers"]
    assert computer["attention_reason"] is None


@pytest.mark.parametrize(
    ("bypass", "deadline", "current_option", "expected"),
    [(False, None, False, "finishing_file"), (False, NOW, True, "busy"), (True, None, True, "busy")],
)
def test_closed_window_copy_follows_the_running_jobs_recorded_close_behavior(
    connection: DBClient, bypass: bool, deadline: str | None, current_option: bool, expected: str,
) -> None:
    _encode_job(connection, "tv/Show/Season 1", status="running", host_key="studio")
    connection.execute(encode_jobs.update().values(
        item_count=1, bypass_schedule=bypass, schedule_close_deadline_at=deadline,
    ))
    jobs = running_encode_jobs_for_hosts(connection, format_eta_seconds=format_eta_seconds)
    computer = _computer(
        "studio", schedule_open=False, active_encode_count=1, finish_current_file=current_option, running_jobs=jobs,
    )
    assert _payload(connection, computers=[computer])["computers"][0]["state"] == expected


def test_non_sample_season_attention_reaches_main_window_without_counting_samples_twice(connection: DBClient) -> None:
    cards = [
        {"prefix": "tv/A/Season 1", "page_state": {"key": "ready_to_compare", "needs_you": True}},
        {"prefix": "tv/B/Season 2", "page_state": {"key": "making_season", "needs_you": True}},
        {"prefix": "tv/C/Season 3", "page_state": {"key": "making_season", "needs_you": True, "primary_action": "review_files"}},
    ]
    facts = _payload(connection, cards=cards)
    assert [sample["prefix"] for sample in facts["samples"]["waiting_on_you"]] == ["tv/A/Season 1"]
    assert [season["prefix"] for season in facts["work"]["seasons_needing_you"]] == ["tv/C/Season 3"]


@pytest.mark.parametrize("state", ["ready_to_compare", "making_season"])
def test_kind_decision_replaces_its_sample_row_but_keeps_other_season_decisions(connection: DBClient, state: str) -> None:
    prefix = "tv/Drama/Season 1"
    cards = [{"prefix": prefix, "page_state": {"key": state, "needs_you": True}},
             {"prefix": "tv/Other/Season 1", "page_state": {"key": "needs_help", "needs_you": True}}]
    kinds = [{"kind": "live_action", "sample_season": prefix, "needs_you": True},
             {"kind": "cartoon", "sample_season": "tv/Other/Season 1", "needs_you": False}]
    facts = app_window_payload(
        connection, library_types=LIBRARY_TYPES, season_cards=cards, computers=[], controller_storage=READY_STORAGE,
        storage_admits_work=True, observed_at=datetime.now(UTC), kinds=kinds,
    )
    assert facts["work"]["kinds_needing_you"] == [{"kind": kinds[0]["kind"], "sample_season": prefix}]
    assert not facts["samples"]["waiting_on_you"]
    assert [season["prefix"] for season in facts["work"]["seasons_needing_you"]] == [cards[1]["prefix"]]


def test_ready_kind_sample_is_one_decision(connection: DBClient) -> None:
    prefix = "tv/Drama/Season 1"
    kind = {"kind": "live_action", "sample_season": prefix, "sample_status": "pending_review", "sample_ready": True,
            "one_time": False, "needs_you": True}
    facts = app_window_payload(
        connection, library_types=LIBRARY_TYPES,
        season_cards=[{"prefix": prefix, "page_state": {"key": "ready_to_compare", "needs_you": True}}],
        computers=[], controller_storage=READY_STORAGE, storage_admits_work=True, observed_at=datetime.now(UTC), kinds=[kind],
    )
    assert [pending["sample_season"] for pending in facts["work"]["kinds_needing_you"]] == [prefix]
    assert not facts["samples"]["waiting_on_you"]


def test_kind_sample_failure_is_one_reachable_decision(connection: DBClient) -> None:
    prefix = "tv/Drama/Season 1"
    facts = app_window_payload(
        connection, library_types=LIBRARY_TYPES,
        season_cards=[{"prefix": prefix, "page_state": {"key": "needs_help", "recovery_kind": "test", "needs_you": True}}],
        computers=[], controller_storage=READY_STORAGE, storage_admits_work=True, observed_at=datetime.now(UTC),
        kinds=[{"kind": "live_action", "sample_season": prefix, "sample_status": "failed",
                "sample_ready": False, "needs_you": True}],
    )
    assert len(facts["work"]["kinds_needing_you"]) == 1
    assert not facts["samples"]["waiting_on_you"] and not facts["work"]["seasons_needing_you"]


@pytest.mark.parametrize("status,ready,settings,asks", [
    ("not_started", False, False, False),
    ("queued", False, False, False),
    ("running", False, False, False),
    ("retry_backoff", False, False, False),
    ("not_started", False, True, True),
    ("pending_review", True, False, True),
    ("pending_review", False, False, True),
    ("choose_size", False, False, True),
    ("choose_balance", False, False, True),
    ("sample_blocked", False, False, True),
    ("failed", False, False, True),
])
def test_a_kind_reaches_needs_you_only_once_it_has_something_to_watch_or_choose(
        connection: DBClient, status: str, ready: bool, settings: bool, asks: bool,
) -> None:
    kind = {"kind": "live_action", "sample_season": None, "sample_status": status, "sample_ready": ready,
            "one_time": False, "settings": [{"show": "tv/Psych"}] if settings else [], "needs_you": True}
    facts = app_window_payload(
        connection, library_types=LIBRARY_TYPES, season_cards=[], computers=[], controller_storage=READY_STORAGE,
        storage_admits_work=True, observed_at=datetime.now(UTC), kinds=[kind],
    )
    assert bool(facts["work"]["kinds_needing_you"]) == asks


@pytest.mark.parametrize("exhausted", [False, True])
@pytest.mark.parametrize("has_kind", [False, True])
def test_automatic_sample_retries_stay_quiet_until_the_existing_retry_limit(
        connection: DBClient, exhausted: bool, has_kind: bool,
) -> None:
    prefix = "tv/Drama/Season 1"
    cards = [{"prefix": prefix, "page_state": {"key": "needs_help", "recovery_kind": "test", "primary_action": "retry_sample",
                                               "failure": "worker_restart", "needs_you": True}}]
    remaking = samples_to_remake(cards, lambda _prefix: SAMPLE_REMAKE_LIMIT if exhausted else 0)
    kinds = [{"kind": "live_action", "sample_season": prefix, "sample_status": "failed",
              "sample_ready": False, "needs_you": True}] if has_kind else []
    facts = app_window_payload(
        connection, library_types=LIBRARY_TYPES, season_cards=cards, kinds=kinds, sample_retries=lambda _: remaking,
        computers=[], controller_storage=READY_STORAGE, storage_admits_work=True, observed_at=datetime.now(UTC),
    )
    assert bool(facts["work"]["kinds_needing_you"]) == (has_kind and exhausted)
    assert bool(facts["samples"]["waiting_on_you"]) == (exhausted and not has_kind)
    assert not facts["work"]["seasons_needing_you"]


def test_biggest_not_started_ranks_movies_with_shows_and_excludes_vr(connection: DBClient) -> None:
    _item(connection, "movies/Feature/part1.mkv", size=600)
    _item(connection, "movies/Feature/part2.mkv", size=500)
    _item(connection, "tv/Series/Season 2/episode.mkv", size=900)
    _item(connection, "other/Trips/Coast.mkv", size=800)
    _item(connection, "other/Trips/Mountains.mkv", size=1500)
    _item(connection, "archive/View only.mkv", size=3000)
    staged = _item(connection, "movies/Started/cut.mkv", size=2000)
    connection.execute(staged_artifacts.insert().values(library_item_id=staged, staging_path="/staged/cut.mkv", updated_at=NOW))

    rows = app_window_payload(
        connection, library_types={**LIBRARY_TYPES, "archive": "movie"}, production_roots=LIBRARY_TYPES.keys(), library=True,
        computers=[], season_cards=[], controller_storage={}, storage_admits_work=True, observed_at=datetime.now(UTC),
    )["biggest_not_started"]

    assert [(row["show_prefix"], row["bytes"]) for row in rows] == [
        ("movies/Feature", 1100), ("tv/Series", 900),
    ]


def test_imported_av1_movie_and_legacy_calibration_do_not_count_as_production_work(connection: DBClient) -> None:
    imported = _item(connection, "movies/Imported/movie.mkv")
    connection.execute(library_items.update().where(library_items.c.id == imported).values(video_codec="av1"))
    sampled = _item(connection, "movies/Sampled/movie.mkv")
    staging_path = "/staging/_calibration/123456789abc/movie.mkv"
    connection.execute(item_events.insert().values(
        library_item_id=sampled, created_at=NOW, event_type="encoding_completed", details_json=json.dumps({"staging_path": staging_path}),
    ))
    connection.execute(staged_artifacts.insert().values(library_item_id=sampled, staging_path=staging_path, updated_at=NOW))

    assert [row["show"] for row in _payload(connection, library=True)["biggest_not_started"]] == ["Sampled"]


def test_finished_lately_includes_replaced_and_kept_non_tv_files_by_date(connection: DBClient) -> None:
    _replaced(connection, "tv/Series/Season 2/episode.mkv", saved=300, at="2026-10-20")
    _replaced(connection, "movies/Feature/feature.mkv", saved=600, at="2026-10-21")
    path = "other/Trips/Coast.mkv"
    _keep_original(connection, _item(connection, path), path, at="2026-10-22")
    _item(connection, "movies/Unfinished.mkv")

    payload = _payload(connection)

    assert [(row["prefix"], row["bytes_saved"]) for row in payload["recently_finished"]] == [
        (path, 0), ("movies/Feature/feature.mkv", 600), ("tv/Series/Season 2", 300),
    ]
    assert payload["space_saved"]["season_count"] == 1


def test_latest_opens_nested_movie_and_vr_files_without_inventing_seasons(connection: DBClient) -> None:
    paths = ["movies/Film/Extras/Clip.mkv", "other/Travel/Season 2/Coast.mkv"]
    for path in paths:
        _event(connection, _item(connection, path), "encoding_completed", NOW)

    events = _payload(connection, library=True)["events"]

    assert [event["rel_path"] for event in events] == paths[::-1]
    assert all(event["season"] is None for event in events)


def test_work_headline_names_a_running_vr_file_under_a_season_named_folder(connection: DBClient) -> None:
    _item(connection, "other/Travel/Season 2/Coast.mkv")
    _encode_job(connection, "other/Travel/Season 2/Coast.mkv", status="running")

    [running] = _payload(connection)["work"]["running_seasons"]

    assert (running["show"], running["season"], running["show_prefix"]) == ("Coast", None, running["prefix"])


def test_storage_wait_preserves_a_separate_computer_recovery_action(connection: DBClient) -> None:
    row = _computer("worker", available=False, check_failure="controller_storage_unavailable",
                    recovery={"status": "action_required", "reason": "The share needs its password."})
    [computer] = _payload(connection, computers=[row])["computers"]
    assert computer["state"] == "recovery_required"
    assert computer["attention_reason"] == row["recovery"]["reason"]


@pytest.fixture
def window_config(tmp_path: Path) -> MediaforceConfig:
    config_path = tmp_path / "config" / "defaults.toml"
    config_path.parent.mkdir()
    config_path.write_bytes(Path(__file__).with_name("fixtures").joinpath("defaults.toml").read_bytes())
    return load_config(config_path)


def _size_question_job(db: DBClient, path: str, file_id: int, manifest: Path) -> None:
    _encode_job(db, path, status="needs_attention")
    manifest.write_text(json.dumps({"items": [{
        "library_item_id": file_id, "rel_path": path, "source_size_bytes": 8000, "duration_seconds": 1,
        "compression_intent": CompressionIntentV1("balanced", "operator", True).to_payload(),
        "resolved_policy": {"video": {"target_size_bytes": 1200, "max_encoded_percent": 80}},
    }]}), encoding="utf-8")
    analysis = {
        "kind": "quality_floor_size_conflict", "retry_strategy": "needs_operator_approval",
        "target_size_bytes": 1200, "proposed_target_size_bytes": 1800, "item_rel_path": path,
    }
    db.execute(encode_jobs.update().where(encode_jobs.c.prefix == path, encode_jobs.c.status == "needs_attention").values(
        manifest_path=str(manifest), error="target_band_violates_quality_floor", progress_json=json.dumps({"failure_analysis": analysis}),
    ))


@pytest.mark.parametrize("root", ["movies", "other"])
def test_main_window_lists_the_file_with_a_size_question_and_drops_it_when_settled(
        tmp_path: Path, window_config: MediaforceConfig, root: str,
) -> None:
    config = window_config
    path = f"{root}/Concert/feature.mkv"
    with open_db(config.paths.db_path) as db:
        file_id = _item(db, path)
        _item(db, "other/Ambiguous.mkv")
        _item(db, "other/Ambiguous.mkv/part.mkv")
        _replaced(db, f"{root}/Concert/bonus.mkv", saved=500, at=NOW)
        _size_question_job(db, path, file_id, tmp_path / "run.json")
    app = create_app(config.paths.config_path)
    window = _route_endpoint(app, "/api/app/summary", "GET")
    assert [file["prefix"] for file in json.loads(asyncio.run(window()).body)["facts"]["work"].get("files_needing_you", [])] == [path]

    detail = _detail(app, "item")(path)
    question = json.loads(detail.body)["facts"]["files"][0]["size_question"]
    decide = _route_endpoint(app, "/api/encode-queue/size-decision", "POST")
    answer = asyncio.run(decide(_json_request({"job_id": question["job_id"], "allow": False})))
    assert json.loads(answer.body)["ok"]
    assert not json.loads(asyncio.run(window()).body)["facts"]["work"]["files_needing_you"]
    updated = _detail(app, "item")(path)
    assert int(updated.headers["X-Mediaforce-Revision"]) > int(detail.headers["X-Mediaforce-Revision"])
    assert json.loads(updated.body)["facts"]["files"][0]["size_question"] is None

    with open_db(config.paths.db_path) as db:
        db.execute(encode_jobs.update().values(status="needs_attention", progress_json=json.dumps({
            "failure_analysis": {"kind": "no_quality_safe_candidate", "item_rel_path": path},
        })))
    assert [row["prefix"] for row in json.loads(asyncio.run(window()).body)["facts"]["work"]["files_needing_you"]] == [path]
    with open_db(config.paths.db_path) as db:
        record_replacement(db, file_id, {"fingerprint": f"fp-{path}"}, "prepared")
    work = json.loads(asyncio.run(window()).body)["facts"]["work"]
    assert [problem["path"] for problem in work["replacement_problems"]] == [path]
    assert not work["files_needing_you"]


@pytest.mark.parametrize("prefix", ["movies/Concert", "other/Festival", "tv/Show/Season 1"])
@pytest.mark.parametrize("allow", [False, True])
def test_answering_the_last_file_size_question_settles_its_shelf_and_window(
        window_config: MediaforceConfig, prefix: str, allow: bool,
) -> None:
    _enable_library_types(window_config)
    names = ["Show.S01E01.mkv", "Show.S01E02.mkv"] if prefix.startswith("tv/") else ["Feature.mkv"]
    paths = [f"{prefix}/{name}" for name in names]
    with open_db(window_config.paths.db_path) as db:
        if prefix.startswith("tv/"):
            _item(db, f"{prefix}/Show.S01E03.mkv", size=4_000_000_000)
        _encode_job(db, paths[0], status="failed")
        db.execute(encode_jobs.update().values(created_at="2025-01-01", manifest_path=str(window_config.paths.project_root / "expired.json")))
        for path in paths:
            file_id = _item(db, path, size=4_000_000_000)
            _size_question_job(db, path, file_id, window_config.paths.project_root / f"{file_id}.json")
        db.execute(library_items.update().values(duration_seconds=3600, width=1920, height=1080))
        _encode_job(db, prefix, status="needs_attention")
        parent = (encode_jobs.c.prefix == prefix) & (encode_jobs.c.status == "needs_attention")
        db.execute(encode_jobs.update().where(parent).values(job_kind="folder", error="target_band_violates_quality_floor"))
        db.execute(encode_jobs.update().where(encode_jobs.c.prefix.in_(paths), encode_jobs.c.status == "needs_attention").values(
            prefix=prefix, parent_job_id=db.scalar(select(encode_jobs.c.job_id).where(parent)), job_kind="shard", manifest_indexes_json="[0]",
        ))
    app = create_app(window_config.paths.config_path)

    def read(page: str) -> dict[str, Any]:
        return json.loads(_get_response(app, f"/api/app/{page}").body)["facts"]

    def shelf() -> dict[str, Any]:
        if prefix.startswith("tv/"):
            return read("facts/library-tv")["shows"][0]["seasons"][0]
        if prefix.startswith("movies/"):
            return read("facts/library-movies")["items"][0]
        return read("facts/library-other")["items"][0]

    detail = _detail(app, "item")
    decide = _route_endpoint(app, "/api/encode-queue/size-decision", "POST")
    for index, path in enumerate(paths):
        assert shelf()["needs_you"]
        files = json.loads(detail(prefix).body)["facts"]["files"]
        questions = {file["rel_path"]: file["size_question"] for file in files if file["size_question"]}
        assert set(questions) == set(paths[index:])
        answer = asyncio.run(decide(_json_request({"job_id": questions[path]["job_id"], "allow": allow})))
        assert json.loads(answer.body)["ok"]
    work = read("summary")["work"]
    assert not (work["titles_needing_you"] or work["seasons_needing_you"] or work["files_needing_you"])
    row = shelf()
    assert not row["needs_you"]
    if allow or not prefix.startswith("tv/"):
        assert row["state"] == ("making_season" if allow else "finished")
    assert {file["stage"] for file in json.loads(detail(prefix).body)["facts"]["files"] if file["rel_path"] in paths} == {"waiting" if allow else "kept_original"}


def test_controller_waits_and_library_settings_do_not_ask_for_each_file(window_config: MediaforceConfig) -> None:
    movie = "movies/Concert/feature.mkv"
    with open_db(window_config.paths.db_path) as db:
        file_id = _item(db, movie, status="encoded")
        db.execute(staged_artifacts.insert().values(library_item_id=file_id, staging_path="/staging/feature.mkv",
                                                     encode_origin="queue", updated_at=NOW))
        _item(db, "other/Clips/clip.mkv")
    app = create_app(window_config.paths.config_path)
    with patch("mediaforce.encoding.episode_progress.controller_work_schedule", return_value=ControllerDigestWindow(admitted=False)), \
            patch("mediaforce.encoding.episode_progress.controller_storage_admission_issue", return_value="storage offline"):
        detail = _detail(app, "item")(movie)
        file = json.loads(detail.body)["facts"]["files"][0]
        assert file["stage"] == "waiting" and file["additional_wait_reasons"] and not file["needs_file_decision"]
        other = _detail(app, "item")("other/Clips")
        [clip] = json.loads(other.body)["facts"]["files"]
        assert clip["wait_reason"] == {"code": "settings_block"} and not clip["needs_file_decision"]
        window = _get_response(app, "/api/app/summary")
        assert not json.loads(window.body)["facts"]["work"]["files_needing_you"]


def _enable_library_types(window_config: MediaforceConfig) -> None:
    window_config.paths.runtime_settings_path.parent.mkdir(parents=True, exist_ok=True)
    window_config.paths.runtime_settings_path.write_text(json.dumps({"media": {"libraries": [
        {"key": key, "type": kind, "path": str(window_config.paths.project_root / key), "availability": "production"}
        for key, kind in LIBRARY_TYPES.items()
    ]}}))


def test_library_sample_sweep_and_shelves_share_title_states(window_config: MediaforceConfig) -> None:
    _enable_library_types(window_config)
    config = load_config(window_config.paths.config_path)
    scopes = ["tv/Series/Season 1", "movies/Feature", "other/Concert"]
    with open_db(config.paths.db_path) as db:
        for index, prefix in enumerate(scopes):
            file_id = _item(db, f"{prefix}/video.mkv", size=(index + 1) * 4_000_000_000)
            db.execute(library_items.update().where(library_items.c.id == file_id).values(duration_seconds=3600, width=1920, height=1080))
            measured = _item(db, f"{prefix}/previous.mkv", status="promoted")
            db.execute(library_items.update().where(library_items.c.id == measured).values(video_codec="av1", duration_seconds=3600, width=1920, height=1080))
            _admit_historical_original(db, measured, dark=0.25)
    app = create_app(config.paths.config_path)

    async def read(topic: str) -> dict[str, Any]:
        return json.loads((await _route_endpoint(app, "/api/app/facts/{topic}", "GET")(topic)).body)["facts"]

    async def read_window() -> dict[str, Any]:
        return json.loads((await _route_endpoint(app, "/api/app/summary", "GET")()).body)["facts"]

    async def shelf_states() -> list[str]:
        return [(await read("library-tv"))["shows"][0]["seasons"][0]["state"],
                (await read("library-movies"))["items"][0]["state"], (await read("library-other"))["items"][0]["state"]]

    def fail_samples(attempt: int) -> None:
        with open_db(config.paths.db_path) as db:
            for prefix in scopes:
                job = f"{prefix}-{attempt}"
                engine_runtime._save_calibration_state(config, prefix, {"mode": "sample", "job_id": job})
                db.execute(calibration_jobs.insert().values(
                    job_id=job, prefix=prefix, status="failed", lane="sample", action="sample", error="Sample interrupted",
                    host_json="{}", policy_json="{}", sample_item_json="{}", created_at=NOW, updated_at=NOW, finished_at=NOW,
                ))

    async def check_sweep() -> None:
        with patch.object(engine_runtime, "_start_background_workers", return_value=None) as workers, \
                patch.object(engine_runtime, "_safe_collect_host_statuses", return_value=[]), patch.object(web_app, "learn_controller_smb_mounts"), \
                patch.object(web_app, "migrate_config_state"), patch.object(web_app, "reserve_mediaforce_database_identity"), \
                patch.object(engine_runtime, "_refresh_metric_support"), patch.object(web_app, "purge_transient_artifacts"), \
                patch.object(engine_actions, "make_sample", return_value={"ok": True}) as make:
            async with app.router.lifespan_context(app):
                sweep = workers.call_args.kwargs["sample_remake_sweep"]
                sweep()
                assert [call.args[0]["prefix"] for call in make.call_args_list] == [scopes[1]]
                make.reset_mock()
                fail_samples(0)
                assert await shelf_states() == ["sample_waiting"] * len(scopes)
                assert not (await read_window())["samples"]["waiting_on_you"]
                sweep()
                assert {call.args[0]["prefix"] for call in make.call_args_list} == set(scopes)
                for attempt in range(1, SAMPLE_REMAKE_LIMIT):
                    fail_samples(attempt)
                assert await shelf_states() == ["needs_help"] * len(scopes)
                window = (await read_window())
                pending = [row["prefix"] for row in window["samples"]["waiting_on_you"]]
                pending += [row["sample_season"] for row in window["work"]["kinds_needing_you"] if row.get("sample_season")]
                assert sorted(pending) == sorted(scopes)
                assert not window["work"]["titles_needing_you"]
                with open_db(config.paths.db_path) as db:
                    db.execute(library_items.update().values(status="promoted"))
                assert await shelf_states() == ["finished"] * len(scopes)
                make.reset_mock()
                sweep()
                assert not make.called
                with open_db(config.paths.db_path) as db:
                    db.execute(calibration_jobs.update().values(status="running"))
                    for file_id in db.scalars(select(library_items.c.id)).all():
                        db.execute(staged_artifacts.insert().values(library_item_id=file_id, staging_path=f"/published/{file_id}",
                                                                   promoted_at="2026-10-25T12:00:00+00:00", updated_at=NOW))
                assert await shelf_states() == ["finished"] * len(scopes)
                assert not (await read_window())["samples"]["waiting_on_you"]

    asyncio.run(check_sweep())


def test_real_window_includes_decisions_from_each_library(window_config: MediaforceConfig) -> None:
    tv = "tv/Series/Season 1"
    choice = "movies/Concert"
    motion_title = "movies/Unclear Motion"
    quiet_title = "movies/Mixed Motion"
    other_motion = "other/Unclear Motion"
    other = "other/Festival"
    budget = "movies/Small Budget"
    concert = "movies/Long Feature"

    _enable_library_types(window_config)
    with open_db(window_config.paths.db_path) as db:
        _item(db, f"{tv}/Series.S01E01.mkv", status="encoded")
        extra_path = f"{choice}/Extras/Bonus.mkv"
        extra_id = _item(db, extra_path)
        other_file = _item(db, f"{other}/Set.mkv", status="encoded")
        db.execute(library_items.update().where(library_items.c.id == other_file).values(duration_seconds=240, width=1920, height=1080))
        budget_id = _item(db, f"{budget}/Feature.mkv", size=360_000_000)
        db.execute(library_items.update().where(library_items.c.id == budget_id).values(duration_seconds=5520))
        concert_file = f"{concert}/Feature.mkv"
        concert_id = _item(db, concert_file, size=4_000_000_000)
        _size_question_job(db, concert_file, concert_id, window_config.paths.project_root / "concert.json")
        for title in (motion_title, quiet_title, other_motion):
            file_id = _item(db, f"{title}/Feature.mkv", size=4_000_000_000)
            summary = _mixed_cadence_summary()
            if title != quiet_title:
                summary["analysis"].update(progressive_frames=450, undetermined_frames=153, tff_frames=0)
            db.execute(library_items.update().where(library_items.c.id == file_id).values(
                cadence_summary_json=json.dumps(reclassify_cadence_summary(summary)), duration_seconds=7200, width=1920, height=1080,
            ))

    app = create_app(window_config.paths.config_path)

    def read(page: str) -> dict[str, Any]:
        return json.loads(_get_response(app, f"/api/app/{page}").body)["facts"]

    window = read("summary")
    held = {row["prefix"]: row for row in window["kept_original"]["held"]}
    for prefix in (motion_title, quiet_title, other_motion):
        assert held[prefix]["reasons"] == ["motion_pattern"]
        assert held[prefix]["season"] is None
    work = window["work"]
    tv_rows = [season for show in read("facts/library-tv")["shows"] for season in show["seasons"] if season["needs_you"]]
    movies = {row["prefix"]: row for row in read("facts/library-movies")["items"]}
    others = read("facts/library-other")["items"]
    assert [row["prefix"] for row in tv_rows] == [tv]
    assert movies[choice]["state"] == "extras_only"
    assert "file_choices" not in movies[choice]
    assert movies[budget]["state"] == "cannot_start"
    budget_file = json.loads(
        _detail(app, "item")(budget).body
    )["facts"]["files"][0]
    assert budget_file["wait_reason"]["code"] == "target_lower_bound_exceeds_source_relative_cap"
    assert movies[concert]["needs_you"]
    assert movies[motion_title]["action"] == "decide_motion"
    assert movies[quiet_title]["state"] == "motion_held"
    assert next(row["action"] for row in others if row["prefix"] == other_motion) == "decide_motion"
    library_waits = {row["prefix"] for row in [*tv_rows, *movies.values(), *others] if row["needs_you"]}
    assert library_waits == {tv, choice, motion_title, other_motion, other, budget, concert}
    counted = [row["prefix"] for row in work["seasons_needing_you"] + work["titles_needing_you"]]
    counted.extend(row["show_prefix"] for row in work["files_needing_you"])
    assert sorted(counted) == sorted(library_waits)

    keep = _route_endpoint(app, "/api/folders/{prefix:path}/keep-title", "POST")
    assert json.loads(asyncio.run(keep(choice, _json_request({"keep": True}))).body)["ok"]
    kept_window = read("summary")["work"]
    assert choice not in {row["prefix"] for row in kept_window["titles_needing_you"]}
    assert motion_title in {row["show_prefix"] for row in kept_window["files_needing_you"]}
    assert json.loads(asyncio.run(keep(choice, _json_request({"keep": False}))).body)["ok"]
    assert choice in {row["prefix"] for row in read("summary")["work"]["titles_needing_you"]}
    with open_db(window_config.paths.db_path) as db:
        record_movie_search(db, extra_id)
    item = json.loads(_detail(app, "item")(choice).body)["facts"]
    assert next(row["state"] for row in read("facts/library-movies")["items"] if row["prefix"] == choice) == item["missing_movie"] == "movie_requested"
    assert choice not in {row["prefix"] for row in read("summary")["work"]["titles_needing_you"]}


def test_a_movie_search_ends_when_the_film_returns_even_if_it_later_disappears(connection: DBClient) -> None:
    title = "movies/Concert"
    film = _item(connection, f"{title}/Concert.mkv", missing=True)
    extra = _item(connection, f"{title}/Extras/Performance.mkv")
    with patch("mediaforce.library.replacement_state.timestamp", return_value=NOW):
        record_movie_search(connection, extra)
    assert title in requested_movie_folders(connection, {title})
    seen = "2026-10-25T12:00:00+00:00"
    connection.execute(update(library_items).where(library_items.c.id == film).values(last_seen_at=seen, missing_since=seen))
    assert title not in requested_movie_folders(connection, {title})
    with patch("mediaforce.library.replacement_state.timestamp", return_value=seen):
        record_replacement(connection, film, {"fingerprint": "feature"}, "searched")
    assert title in requested_movie_folders(connection, {title})


def test_replacement_keeps_an_independent_title_destination_conflict_visible(window_config: MediaforceConfig) -> None:
    title = "movies/Two Cuts"
    original = f"{title}/Film.mp4"
    with open_db(window_config.paths.db_path) as db:
        file_id = _item(db, original, status="encoded")
        _item(db, f"{title}/Film.mkv", status="promoted")
        db.execute(staged_artifacts.insert().values(library_item_id=file_id, staging_path="/staging/Film.mkv", updated_at=NOW))
        record_replacement(db, file_id, {"fingerprint": f"fp-{original}"}, "prepared")
    app = create_app(window_config.paths.config_path)
    with patch("mediaforce.library.movie_library.probe_media_path", side_effect=AssertionError("probed shared media")):
        window = _get_response(app, "/api/app/summary")
        movies = _get_response(app, "/api/app/facts/library-movies")
    work = json.loads(window.body)["facts"]["work"]
    assert [row["path"] for row in work["replacement_problems"]] == [original]
    [waiting] = work["titles_needing_you"]
    [movie] = json.loads(movies.body)["facts"]["items"]
    assert waiting["prefix"] == movie["prefix"] == title and movie["needs_you"]
    assert waiting["reason"] == "destination_conflict"


def test_reconciliation_during_a_stalled_summary_read_waits_for_post_action_facts(window_config: MediaforceConfig) -> None:
    from threading import Event

    from starlette.types import Message
    from test_release_work import request_over_http

    with open_db(window_config.paths.db_path):
        pass
    app = create_app(window_config.paths.config_path)
    read_window = _route_endpoint(app, "/api/app/summary", "GET")
    release, reading = Event(), Event()
    original = engine_runtime._list_library_detail_cards

    def stalled(*args: Any, **kwargs: Any) -> Any:
        reading.set()
        if not release.wait(10):
            raise TimeoutError
        return original(*args, **kwargs)

    async def check() -> None:
        with patch.object(engine_runtime, "_list_library_detail_cards", side_effect=stalled) as calculate:
            try:
                with patch("mediaforce.web.routes.app_summary.FACT_WAIT_SECONDS", 0.05):
                    first = asyncio.create_task(read_window())
                    assert await asyncio.to_thread(reading.wait, 5)
                    assert (await first).status_code == 503
                    assert (await read_window()).status_code == 503
                collecting = asyncio.create_task(read_window(reconcile=True))
                await asyncio.sleep(0)
                messages: list[Message] = []
                await request_over_http(app, messages, method="POST", path="/api/encode-queue/pause")
                assert messages[0]["status"] == 200
                with patch("mediaforce.web.routes.app_summary.FACT_WAIT_SECONDS", 0.05):
                    assert (await read_window(reconcile=True)).status_code == 503
                assert calculate.call_count == 1
            finally:
                release.set()
            await collecting
            result = await read_window(reconcile=True)
            assert result.status_code == 200
            assert json.loads(result.body)["facts"]["work"]["paused_by_owner"]

    asyncio.run(check())


def test_library_facts_share_one_build_and_ignore_encode_progress(window_config: MediaforceConfig) -> None:
    from mediaforce.tuning import kind_approvals
    from starlette.types import Message
    from test_release_work import request_over_http

    _enable_library_types(window_config)
    path = "tv/Series/Season 1/episode.mkv"
    with open_db(window_config.paths.db_path) as seed:
        _item(seed, path)
        _encode_job(seed, path, status="running")
    app = create_app(window_config.paths.config_path)

    async def check() -> None:
        read = _route_endpoint(app, "/api/app/facts/{topic}", "GET")
        changes = app.state.summary_read.changes()
        try:
            for retired in ("tv-shows", "movies", "other", "kinds"):
                messages: list[Message] = []
                await request_over_http(app, messages, path=f"/api/app/{retired}")
                assert messages[0]["status"] == 404
            with (
                patch.object(web_app, "tv_title_facts", wraps=web_app.tv_title_facts) as titles,
                patch.object(web_app, "kinds_payload", wraps=web_app.kinds_payload) as kinds,
                patch.object(kind_approvals, "season_kind_report", wraps=kind_approvals.season_kind_report) as report,
            ):
                first = json.loads((await anext(changes)).removeprefix("data: "))
                assert {"library", "library-tv", "library-movies", "library-other", "kinds"} <= first["revisions"].keys()
                assert not (titles.called or kinds.called or report.called)

                library = json.loads((await read("library")).body)
                tv = await read("library-tv")
                looks = await read("kinds")
                await _route_endpoint(app, "/api/app/summary", "GET")()
                assert "approved_not_started" in library["facts"]
                assert tv.status_code == looks.status_code == 200
                assert tv.body == (await read("library-tv")).body
                with open_db(window_config.paths.db_path) as writer:
                    writer.execute(encode_jobs.update().values(progress_json='{"percent": 12}', updated_at="2026-10-25T12:00:00Z"))
                app.state.summary_read.observe()
                assert tv.body == (await read("library-tv")).body
                assert looks.body == (await read("kinds")).body
                titles.assert_called_once()
                kinds.assert_called_once()
                report.assert_called_once()

                with open_db(window_config.paths.db_path) as writer:
                    _item(writer, "tv/New Show/Season 1/episode.mkv")
                app.state.summary_read.observe()
                change = json.loads((await anext(changes)).removeprefix("data: "))
                assert change["revision"] > first["revisions"][change["topic"]]
                after = json.loads((await read("library-tv")).body)
                assert {show["show"] for show in after["facts"]["shows"]} == {"Series", "New Show"}

                savings = json.loads((await read("savings")).body)["facts"]
                assert savings["space_saved"]["history"]
                assert "samples" not in savings
        finally:
            await changes.aclose()
            await app.state.summary_read.finish()

    asyncio.run(check())


def test_savings_and_cleanup_reads_share_revisions_and_reconcile_external_backups(window_config: MediaforceConfig) -> None:
    from sqlalchemy.exc import OperationalError
    from starlette.types import Message
    from mediaforce.library import calculation_reuse
    from test_release_work import request_over_http

    _enable_library_types(window_config)
    relative = "tv/Series/Season 1/episode.mkv"
    backup = window_config.archive_root / relative
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_bytes(b"original")
    with open_db(window_config.paths.db_path) as db:
        item_id = _replaced(db, relative, saved=200, at=NOW)
        db.execute(staged_artifacts.update().where(staged_artifacts.c.library_item_id == item_id).values(archived_source_path=str(backup)))
        unpublished = _item(db, "tv/Another Series/Season 1/episode.mkv")
        db.execute(staged_artifacts.insert().values(
            library_item_id=unpublished, staging_path="/staging/waiting.mkv", updated_at=NOW,
        ))
        db.commit()
        _encode_job(db, relative, status="running")
    app = create_app(window_config.paths.config_path)

    async def check() -> None:
        read = _route_endpoint(app, "/api/app/facts/{topic}", "GET")
        preview = _route_endpoint(app, "/api/archive-cleanup/preview", "GET")
        observer = app.state.summary_read
        changes = observer.changes()
        try:
            for path in ("/api/app/main-window", "/api/completed", "/api/archive-cleanup"):
                messages: list[Message] = []
                await request_over_http(app, messages, path=path)
                assert messages[0]["status"] == 404
            with (patch.object(web_app, "space_saved_facts", wraps=web_app.space_saved_facts) as savings_build,
                  patch.object(web_app, "list_completed_folders", wraps=web_app.list_completed_folders) as folder_build):
                first = json.loads((await anext(changes)).removeprefix("data: "))
                assert {"savings", "cleanup", "backup-deletion"} <= first["revisions"].keys()
                savings_build.assert_not_called()
                folder_build.assert_not_called()
                savings = await read("savings")
                cleanup = await read("cleanup")
                assert json.loads(savings.body)["facts"]["space_saved"]["bytes"] == 200
                cleanup_facts = json.loads(cleanup.body)["facts"]
                assert cleanup_facts["file_count"] == 1
                assert cleanup_facts["folders"][0]["archived_backup_size_bytes"] == len(b"original")

                with open_db(window_config.paths.db_path) as writer:
                    writer.execute(staged_artifacts.update().where(staged_artifacts.c.library_item_id == unpublished).values(
                        validation_json='{"automatic_publish": {"state": "waiting", "retry_after": 1}}',
                        updated_at="2026-10-24T12:01:00+00:00",
                    ))
                    writer.commit()
                observer.observe()
                assert (await read("savings")).body == savings.body
                assert (await read("cleanup")).body == cleanup.body
                savings_build.assert_called_once()
                folder_build.assert_called_once()

                with patch.object(calculation_reuse, "_saved_input_digest", wraps=calculation_reuse._saved_input_digest) as digest:
                    with open_db(window_config.paths.db_path) as writer:
                        writer.execute(encode_jobs.update().values(progress_json='{"percent": 20}'))
                        writer.commit()
                    assert (await read("savings")).body == savings.body
                    assert (await read("cleanup")).body == cleanup.body
                    digest.assert_not_called()

                with open_db(window_config.paths.db_path) as writer:
                    writer.execute(staged_artifacts.update().where(staged_artifacts.c.library_item_id == unpublished).values(
                        archived_source_path=str(backup),
                    ))
                    writer.commit()
                protected = json.loads((await read("cleanup")).body)
                assert protected["facts"]["file_count"] == 0
                assert protected["revision"] > json.loads(cleanup.body)["revision"]
                with open_db(window_config.paths.db_path) as writer:
                    writer.execute(staged_artifacts.update().where(staged_artifacts.c.library_item_id == unpublished).values(
                        promoted_at=NOW,
                    ))
                    writer.commit()
                cleanup = await read("cleanup")
                assert json.loads(cleanup.body)["facts"]["file_count"] == 1
                assert json.loads(cleanup.body)["revision"] > protected["revision"]

                backup.unlink()
                assert (await read("cleanup")).body == cleanup.body
                assert json.loads(preview().body)["file_count"] == 0
                reconciled = json.loads((await read("cleanup", reconcile=True)).body)
                assert reconciled["facts"]["file_count"] == 0
                assert reconciled["facts"]["folders"] == []
                assert reconciled["revision"] > json.loads(cleanup.body)["revision"]

                with open_db(window_config.paths.db_path) as writer:
                    writer.execute(staged_artifacts.update().where(staged_artifacts.c.library_item_id == unpublished).values(
                        updated_at="2026-10-24T12:02:00+00:00",
                    ))
                    writer.commit()
                interrupted = OperationalError("SELECT", (), OSError("temporary database read failure"))
                with patch.object(calculation_reuse, "_saved_input_digest", side_effect=interrupted):
                    assert (await read("savings")).status_code == 500

                with open_db(window_config.paths.db_path) as writer:
                    writer.execute(staged_artifacts.update().where(staged_artifacts.c.library_item_id == item_id).values(bytes_saved=300))
                    writer.commit()
                observer.observe()
                advanced = json.loads((await read("savings")).body)
                assert advanced["facts"]["space_saved"]["bytes"] == 300
                assert advanced["revision"] > json.loads(savings.body)["revision"]

                with open_db(window_config.paths.db_path) as writer:
                    writer.execute(staged_artifacts.update().where(staged_artifacts.c.library_item_id == item_id).values(source_size_bytes=6000))
                    writer.commit()
                resized = json.loads((await read("savings")).body)
                assert resized["facts"]["original_backups"]["bytes"] == 6000
                assert resized["revision"] > advanced["revision"]
        finally:
            await changes.aclose()
            await observer.finish()

    asyncio.run(check())


def test_cleanup_facts_recover_after_storage_returns(window_config: MediaforceConfig) -> None:
    from storage_outage import storage_outage

    backup = window_config.archive_root / "tv/Series/Season 1/episode.mkv"
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_bytes(b"original")
    with open_db(window_config.paths.db_path):
        pass
    app = create_app(window_config.paths.config_path)

    async def check() -> None:
        observer = app.state.summary_read
        try:
            with storage_outage(backup):
                unavailable = json.loads((await observer.response(name="cleanup")).body)
            assert unavailable["facts"]["waiting_reason"]
            assert unavailable["facts"]["file_count"] == 0
            deadline = datetime.fromisoformat(unavailable["facts"]["valid_until"])
            with patch.object(observer, "_now", return_value=deadline):
                recovered = json.loads((await observer.response(name="cleanup")).body)
            assert recovered["revision"] > unavailable["revision"]
            assert recovered["facts"]["file_count"] == 1
            assert recovered["facts"]["total_size_bytes"] == len(b"original")
            assert not recovered["facts"].get("waiting_reason")
        finally:
            await observer.finish()

    asyncio.run(check())


def test_kind_facts_do_not_keep_a_config_snapshot_that_lost_a_settings_race(window_config: MediaforceConfig) -> None:
    from mediaforce.tuning.size_goals import tallest_picture

    with open_db(window_config.paths.db_path):
        pass
    app = create_app(window_config.paths.config_path)
    stale = load_config(window_config.paths.config_path)
    settings = window_config.paths.runtime_settings_path
    settings.parent.mkdir(parents=True, exist_ok=True)

    def write_during_first_build(config_path: Path) -> MediaforceConfig:
        if settings.exists():
            return load_config(config_path)
        settings.write_text(json.dumps({"video": {"max_height": 720, "resolution_intent_mode": "max_height"}}))
        return stale

    async def check() -> None:
        try:
            with patch.object(web_app, "load_config", side_effect=write_during_first_build):
                await app.state.summary_read.response(name="kinds")
                fresh = json.loads((await app.state.summary_read.response(name="kinds")).body)["facts"]
            expected = tallest_picture(load_config(window_config.paths.config_path).video)
            assert expected != tallest_picture(stale.video)
            assert fresh["tallest_picture"] == expected
        finally:
            await app.state.summary_read.finish()

    asyncio.run(check())


def test_reconciling_kinds_rechecks_nested_review_files(window_config: MediaforceConfig) -> None:
    with open_db(window_config.paths.db_path):
        pass
    clip = window_config.paths.review_dir / "run" / "item-00" / "review.mkv"
    clip.parent.mkdir(parents=True)
    clip.touch()
    app = create_app(window_config.paths.config_path)

    def available(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"kinds": [], "sample_available": clip.exists()}

    async def check() -> None:
        try:
            with patch.object(web_app, "kinds_payload", side_effect=available):
                first = await app.state.summary_read.response(name="kinds")
                clip.unlink()
                repaired = await app.state.summary_read.response(name="kinds", reconcile=True)
            assert json.loads(first.body)["facts"]["sample_available"]
            assert not json.loads(repaired.body)["facts"]["sample_available"]
        finally:
            await app.state.summary_read.finish()

    asyncio.run(check())


def test_library_rebuilds_when_an_acquisition_hold_expires(window_config: MediaforceConfig) -> None:
    from mediaforce.library.candidate_selection import project_candidates

    _enable_library_types(window_config)
    now = datetime.now(UTC)
    with open_db(window_config.paths.db_path) as db:
        _item(db, "tv/New Show/Season 1/episode.mkv")
        db.execute(library_items.update().values(discovered_at=now.isoformat(), mtime_ns=int(now.timestamp() * 1e9)))
        config = load_config(window_config.paths.config_path)
        [decision] = project_candidates(db, config, prefixes=["tv"], now=now)
        expected = min(reason.release_at for reason in decision.hold_reasons if reason.release_at is not None)
    app = create_app(window_config.paths.config_path)
    read_detail = _route_endpoint(app, "/api/app/facts/{kind}/{prefix:path}", "GET")
    detail_request = Request({"type": "http", "method": "GET"})

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(now.timestamp(), tz)

    async def check() -> None:
        nonlocal now
        try:
            with (patch.object(web_app, "datetime", Clock), patch.object(engine_actions, "datetime", Clock),
                  patch.object(app.state.summary_read, "_now", lambda: now)):
                before = await app.state.summary_read.response(name="library-tv")
                summary = await app.state.summary_read.response()
                assert datetime.fromisoformat(before.headers["X-Mediaforce-Valid-Until"]) == expected
                assert datetime.fromisoformat(summary.headers["X-Mediaforce-Valid-Until"]) == expected
                assert "recent_acquisition" in json.loads(summary.body)["facts"]["kept_original"]["held"][0]["reasons"]

                details = {kind: await read_detail(kind, "tv/New Show/Season 1", detail_request)
                           for kind in ("item", "sample")}
                assert all(datetime.fromisoformat(fact.headers["X-Mediaforce-Valid-Until"]) == expected for fact in details.values())

                now = expected
                for detail_kind, earlier in details.items():
                    latest = await read_detail(detail_kind, "tv/New Show/Season 1", detail_request)
                    assert latest.status_code == 200
                    assert latest.headers["X-Mediaforce-Revision"] != earlier.headers["X-Mediaforce-Revision"]
                after = await app.state.summary_read.response(name="library-tv")
                assert after.status_code == 200
                assert after.headers["X-Mediaforce-Revision"] != before.headers["X-Mediaforce-Revision"]
                after_summary = await app.state.summary_read.response()
                held = json.loads(after_summary.body)["facts"]["kept_original"]["held"]
                assert all("recent_acquisition" not in season["reasons"] for season in held)
        finally:
            await app.state.summary_read.finish()

    asyncio.run(check())


def test_next_request_collects_a_read_that_finished_after_the_request_timed_out() -> None:
    from fastapi.responses import JSONResponse
    from threading import Event
    from mediaforce.web.routes.app_summary import FactRead

    release = Event()

    def payload() -> dict[str, bool]:
        assert release.wait(5)
        return {"complete": True}

    async def check() -> None:
        with patch("mediaforce.web.routes.app_summary.FACT_WAIT_SECONDS", 0):
            read = FactRead(payload, lambda _, facts: JSONResponse(facts))
            try:
                assert (await read.response()).status_code == 503
            finally:
                release.set()
            await read.finish()
            completed = await read.response()
            assert completed.status_code == 200 and json.loads(completed.body)["complete"]

    asyncio.run(check())


def test_mac_pages_name_each_media_file_and_keep_its_exact_path(window_config: MediaforceConfig) -> None:
    _enable_library_types(window_config)
    season = "tv/Lantern Watch (2021)/Season 2"
    episode = f"{season}/Remastered.S02E24.The.Night.Bell.1080p.BDRip.mkv"
    movie = "movies/Copper Moon (2015)"
    film = f"{movie}/Copper.Moon.2015.Extended.Cut.PROPER.UHD.BluRay.mkv"
    extra = f"{movie}/Copper.Moon.2015.Extras.1080p.BluRay.Remux.mkv"
    scenes = f"{movie}/Copper.Moon.Deleted.Scenes.1080p.mkv"
    theatrical = [f"{movie}/Copper.Moon.2015.{resolution}.mkv" for resolution in ("1080p", "2160p")]
    other = "other/Sample_Trip_S01E02-3d-7680x3840-60fps-oculusrift_uhq.mp4"
    collection = "other/Dr. Cedar Field Notes 5K"
    second_collection = "other/Dr. Cedar Field Notes 8K"
    clips = {
        f"{collection}/Morning Walk - 4096x2048_2160p.mp4": "Morning Walk",
        f"{collection}/Morning Walk - 5400x2700_1080p.mp4": "Morning Walk",
        f"{collection}/Harbor_7k_180_LR.mp4": "Harbor",
        f"{collection}/Courtyard 5K 3D.mp4": "Courtyard",
        f"{collection}/Old Pier Oculus.mp4": "Old Pier",
        f"{collection}/Oculus Trail 59.94fps.mp4": "Oculus Trail",
        f"{collection}/Painted Arch 3D.mp4": "Painted Arch 3D",
        f"{collection}/Harbor 5K Run.mp4": "Harbor 5K Run",
    }
    with open_db(window_config.paths.db_path) as db:
        for path in (episode, film, other, *theatrical):
            item_id = _replaced(db, path, saved=600, at=NOW)
            _event(db, item_id, "promotion_completed", NOW)
        _item(db, extra)
        _item(db, scenes)
        for path in clips:
            _item(db, path)
        _item(db, f"{second_collection}/Evening walk.mp4")
        spatial_name = catalog_media_names(db, {"other": "spatial"})
        assert spatial_name(other) == "Sample Trip S01E02"
        assert len({spatial_name(path) for path in clips}) == len(clips)

    app = create_app(window_config.paths.config_path)
    item = _detail(app, "item")
    names = {episode: "Lantern Watch (2021), Season 2, Episode 24", film: f"Copper Moon (2015), {infer_edition_label('Extended Cut')}",
             extra: "Copper Moon (2015), Extras", other: "Sample Trip S01E02", scenes: "Copper Moon (2015), Deleted scenes",
             theatrical[0]: "Copper Moon (2015), 1080p copy", theatrical[1]: "Copper Moon (2015), 4K copy"}
    for prefix in (season, movie, extra, other, *theatrical):
        detail = json.loads(item(prefix).body)["facts"]
        for file in detail["files"]:
            assert file["display_name"] == names[file["rel_path"]]
            assert file["name"] == Path(file["rel_path"]).name
        if prefix == other:
            assert detail["files"][0]["episode"] is None
        if prefix in (extra, other, *theatrical):
            assert detail["title"] == names[prefix]

    sample = _detail(app, "sample")
    for path in (other, *theatrical):
        assert json.loads(sample(path).body)["facts"]["show"] == names[path]
    window = json.loads(_get_response(app, "/api/app/summary").body)["facts"]
    assert {event["rel_path"]: event["display_name"] for event in json.loads(_get_response(app, "/api/app/facts/library").body)["facts"]["events"]} == {
        path: names[path] for path in (episode, film, other, *theatrical)
    }
    finished = {row["prefix"]: row["show"] for row in window["recently_finished"]}
    for path in (film, other, *theatrical):
        assert finished[path] == names[path]
    decision = next(row for row in window["work"]["titles_needing_you"] if row["prefix"] == movie)
    assert decision["file_choice_names"] == {extra: names[extra], scenes: names[scenes]}
    rows = json.loads(_get_response(app, "/api/app/facts/library-other").body)["facts"]["items"]
    titles = {row["prefix"]: row["title"] for row in rows}
    assert titles[other] == names[other]
    assert titles[collection] != titles[second_collection]
    for prefix in (collection, second_collection):
        assert titles[prefix].startswith("Dr. Cedar Field Notes")
        assert "5K" not in titles[prefix] and "8K" not in titles[prefix]
        assert json.loads(item(prefix).body)["facts"]["title"] == titles[prefix]
    with open_db(window_config.paths.db_path) as db:
        for prefix in (collection, second_collection):
            _encode_job(db, prefix, status="running")
            db.execute(calibration_jobs.insert().values(
                job_id=prefix, prefix=prefix, status="pending_review", lane="sample", action="sample",
                host_json="{}", policy_json="{}", sample_item_json="{}", created_at=NOW, updated_at=NOW, finished_at=NOW,
            ))
        config = load_config(window_config.paths.config_path)
        cards = library_file_sample_cards(db, config, engine_runtime._page_state_sources(), set())
        assert {card["prefix"]: card["show"] for card in cards} == {prefix: titles[prefix] for prefix in (collection, second_collection)}
    work = json.loads(_get_response(app, "/api/app/summary").body)["facts"]["work"]
    assert {row["prefix"]: row["show"] for row in work["running_seasons"]} == {card["prefix"]: card["show"] for card in cards}
    files = json.loads(item(collection).body)["facts"]["files"]
    assert {file["rel_path"]: file["name"] for file in files} == {path: Path(path).name for path in clips}
    assert len({file["display_name"] for file in files}) == len(clips)
    for file in files:
        expected = clips[file["rel_path"]]
        if expected == "Morning Walk":
            assert file["display_name"].startswith(expected)
            assert not any(tag in file["display_name"] for tag in ("4096", "5400", "2160p", "1080p", "4K"))
        else:
            assert file["display_name"] == expected

    missing = theatrical[0]
    with open_db(window_config.paths.db_path) as db:
        item_id = db.execute(select(library_items.c.id).where(library_items.c.rel_path == missing)).scalar_one()
        db.execute(library_items.update().where(library_items.c.id == item_id).values(missing_since=NOW))
        record_replacement(db, item_id, {"fingerprint": f"fp-{missing}"}, "deleted")
    choices = {file["rel_path"]: file["display_name"] for file in json.loads(item(movie).body)["facts"]["files"]}
    assert choices[missing] != choices[theatrical[1]]
    assert "missing original" in choices[missing]
