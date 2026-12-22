import asyncio
import json
import subprocess
import sys
from collections import OrderedDict
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import Future
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any

import pytest
from starlette.requests import Request

from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient, open_db, open_readonly_db
from mediaforce.core.db_migrations import run_migrations
from mediaforce.core.db_tables import encode_jobs, library_item_evidence_state, staged_artifacts
from mediaforce.hosts.types import HostStatus
from mediaforce.library.background_work import set_background_work_paused
from mediaforce.library.calculation_reuse import LibraryCalculations
from mediaforce.library import original_registration
from mediaforce.web.app import DETAIL_PROGRESS_INTERVAL, create_app
from mediaforce.web.routes import app_summary
from mediaforce.web.routes.app_summary import AppSummaryRead, directory_inputs
from mediaforce.hosts import host_status
from mediaforce.web.runtime import app_activity, app_computers
from mediaforce.web.runtime.app_window import app_window_payload
from test_app_window import LIBRARY_TYPES, NOW, READY_STORAGE, _computer, _encode_job, _item, window_config
from test_web_route_security import _route_endpoint


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "library.sqlite3"
    run_migrations(path)
    with open_db(path):
        return path


def test_stream_observes_a_second_connection_but_ignores_encode_progress(database: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_summary, "OBSERVATION_INTERVAL", 0)
    monkeypatch.setattr(app_summary, "HEARTBEAT_INTERVAL", 0)
    builds: list[None] = []

    def build() -> dict:
        builds.append(None)
        return {"valid_until": None}

    async def check() -> None:
        summary = AppSummaryRead(database, LibraryCalculations(), lambda: (), build)
        changes = summary.changes()
        try:
            first = json.loads((await anext(changes)).removeprefix("data: "))
            assert first["revisions"] == {"summary": first["revision"]}
            assert (await anext(changes)).startswith(":")
            subprocess.run(
                [sys.executable, "-c", """
import sqlite3
import sys

with sqlite3.connect(sys.argv[1]) as writer:
    writer.execute(
        "INSERT INTO encode_jobs (job_id, prefix, status, manifest_path, host_json, created_at, updated_at) "
        "VALUES ('job', 'tv/Show/Season 1', 'running', '/manifest', '{}', 'start', 'start')"
    )
""", str(database)],
                check=True,
            )
            next_event = json.loads((await anext(changes)).removeprefix("data: "))
            assert next_event["instance"] == first["instance"]
            assert next_event["revision"] > first["revision"]
            response = await summary.response()
            assert json.loads(response.body)["revision"] == next_event["revision"]
            with open_db(database) as writer:
                writer.execute(encode_jobs.update().values(progress_json='{"percent_complete":50}', updated_at="later"))
            assert await summary.response() is response
            assert len(builds) == 1
            with open_db(database) as writer:
                writer.execute(encode_jobs.update().values(progress_json='{"failure_analysis":{"kind":"size_conflict"}}'))
            changed = await summary.response()
            assert json.loads(changed.body)["revision"] > next_event["revision"]
            assert len(builds) == 2
            with open_db(database) as writer:
                item = _item(writer, "tv/Show/Season 1/file.mkv")
                writer.execute(library_item_evidence_state.insert().values(
                    library_item_id=item, evidence_kind="picture", state="unknown", policy_hash="policy", updated_at="start",
                ))
            before_heartbeat = summary.observe()
            with open_db(database) as writer:
                writer.execute(library_item_evidence_state.update().values(heartbeat_at="later", updated_at="later"))
            assert summary.observe() == before_heartbeat
            summary.stop_streams()
            with pytest.raises(StopAsyncIteration):
                await anext(changes)
        finally:
            await changes.aclose()
            await summary.finish()

    asyncio.run(check())


@pytest.mark.parametrize("suffix", [".json", ".dismissed"])
def test_original_receipts_invalidate_on_add_replace_and_remove(database: Path, tmp_path: Path, suffix: str) -> None:
    directory = tmp_path / "receipts"
    receipt = directory / f"source{suffix}"

    async def check() -> None:
        summary = AppSummaryRead(database, LibraryCalculations(), lambda: directory_inputs(directory, ".json", ".dismissed"),
                                 lambda: {"valid_until": None})
        try:
            first = summary.observe()
            directory.mkdir()
            receipt.write_text("one")
            added = summary.observe()
            temporary = directory / "receipt.tmp"
            temporary.write_text("two")
            temporary.replace(receipt)
            replaced = summary.observe()
            receipt.unlink()
            removed = summary.observe()
            assert first < added < replaced < removed
        finally:
            await summary.finish()

    asyncio.run(check())


def test_time_boundary_expires_the_summary_without_a_commit(database: Path) -> None:
    with open_db(database) as writer:
        _item(writer, "tv/Show/Season 1/episode.mkv")
    before = datetime(2026, 10, 24, 12, tzinfo=UTC)
    deadline = before + timedelta(seconds=5)
    now = before

    def build() -> dict:
        with open_readonly_db(database) as reader:
            return app_window_payload(
                reader, library_types=LIBRARY_TYPES, season_cards=[],
                computers=[_computer("studio", schedule_open=now < deadline, schedule_closes_at=deadline.isoformat())],
                controller_storage=READY_STORAGE, storage_admits_work=True, observed_at=now,
            )

    async def check() -> None:
        nonlocal now
        summary = AppSummaryRead(database, LibraryCalculations(), lambda: (), build, now=lambda: now)
        try:
            before_reply = json.loads((await summary.response()).body)
            assert before_reply["facts"]["valid_until"] == deadline.isoformat()
            assert "history" not in before_reply["facts"]["space_saved"]
            assert "approved_not_started" not in before_reply["facts"]["samples"]
            assert before_reply["facts"]["computers"][0]["state"] == "ready"
            now = deadline
            after_reply = json.loads((await summary.response()).body)
            assert after_reply["revision"] > before_reply["revision"]
            assert after_reply["facts"]["computers"][0]["state"] == "outside_schedule"
        finally:
            await summary.finish()

    asyncio.run(check())


def test_host_full_refresh_async_completion_and_key_change_invalidate_summary(
        database: Path, window_config: MediaforceConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = window_config
    status = HostStatus("studio", "Studio", "local", 0, ["encode_queue"], True, "Ready", [])
    key = host_status._host_status_cache_key(config)
    monkeypatch.setattr(host_status, "_HOST_STATUS_CACHE_KEY", key)
    monkeypatch.setattr(host_status, "_HOST_STATUS_CACHE_VALUE", [])
    monkeypatch.setattr(host_status, "_HOST_STATUS_CACHE_FETCHED_AT", 0)
    monkeypatch.setattr(host_status, "_HOST_STATUS_CACHE_REVISION", 0)
    monkeypatch.setattr(host_status, "_HOST_STATUS_CACHE_REFRESH_FUTURE", None)
    monkeypatch.setattr(host_status, "_host_status_refresh_payload", lambda *_args, **_kwargs: (key, [status]))

    async def check() -> None:
        summary = AppSummaryRead(database, LibraryCalculations(), lambda: host_status.host_status_inputs(config), lambda: {})
        try:
            first = summary.observe()
            host_status.refresh_host_status_cache(config)
            synchronous = summary.observe()
            future = Future()
            future.set_result((key, [replace(status, available=False)]))
            host_status._HOST_STATUS_CACHE_REFRESH_FUTURE = future
            asynchronous = summary.observe()
            older_refresh = Future()
            older_refresh.set_result((key, [status]))
            host_status._HOST_STATUS_CACHE_REFRESH_FUTURE = older_refresh
            latest = replace(status, available=False, check_failure="new_name")
            host_status.publish_host_status(config, latest)
            assert host_status.cached_host_statuses(config) == [latest]
            published = summary.observe()
            config.paths.runtime_settings_path.parent.mkdir(parents=True, exist_ok=True)
            config.paths.runtime_settings_path.write_text("{}")
            invalidated = summary.observe()
            assert first < synchronous < asynchronous < published < invalidated
        finally:
            await summary.finish()

    asyncio.run(check())


def test_app_summary_route_observes_external_writes(
        window_config: MediaforceConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = window_config.paths.db_path
    with open_db(path) as writer:
        _encode_job(writer, "tv/Show/Season 1", status="running")
    receipts = tmp_path / "confirmations"
    monkeypatch.setattr(original_registration, "confirmation_directory", lambda: receipts)
    app = create_app(window_config.paths.config_path)
    read_summary = _route_endpoint(app, "/api/app/summary", "GET")

    async def check() -> None:
        first = await read_summary()
        assert first.status_code == 200
        before = json.loads(first.body)
        assert json.loads((await read_summary()).body)["revision"] == before["revision"]
        assert not before["facts"]["work"]["paused_by_owner"]
        assert before["facts"]["work"]["running_seasons"][0]["show"] == "Show"
        with open_db(path) as pause_writer:
            set_background_work_paused(pause_writer, is_paused=True)
        paused = json.loads((await read_summary()).body)
        assert paused["revision"] > before["revision"]
        assert paused["facts"]["work"]["paused_by_owner"]
        receipts.mkdir()
        (receipts / "request.dismissed").write_text("{}")
        dismissed = json.loads((await read_summary()).body)
        assert dismissed["revision"] > paused["revision"]
        state = window_config.paths.web_state_dir
        state.mkdir(exist_ok=True)
        (state / "tv-show-season-1.json").write_text("{}")
        calibrated = json.loads((await read_summary()).body)
        assert calibrated["revision"] > dismissed["revision"]

    async def run_in_request_context() -> None:
        try:
            await asyncio.create_task(check())
        finally:
            await app.state.summary_read.finish()

    asyncio.run(run_in_request_context())


def test_work_topics_are_lazy_and_live_progress_does_not_rebuild_unrelated_facts(
        window_config: MediaforceConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_summary, "OBSERVATION_INTERVAL", 0)
    path = window_config.paths.db_path
    with open_db(path) as writer:
        _encode_job(writer, "tv/Show/Season 1", status="running", host_key="studio")
        writer.execute(encode_jobs.update().values(progress_json='{"percent_complete":25}'))

    counts: dict[str, int] = {}

    def measure(topic: str, build: Callable[..., dict]) -> Callable[..., dict]:
        def record(*args: Any, **kwargs: Any) -> dict:
            counts[topic] = counts.get(topic, 0) + 1
            return build(*args, **kwargs)

        return record

    monkeypatch.setattr(app_computers, "computer_facts", measure("computers", app_computers.computer_facts))
    monkeypatch.setattr(app_computers, "running_file", measure("running", app_computers.running_file))
    monkeypatch.setattr(app_activity, "work_forecast", measure("forecast", app_activity.work_forecast))
    app = create_app(window_config.paths.config_path)
    summary = app.state.summary_read
    read = _route_endpoint(app, "/api/app/facts/{topic}", "GET")

    async def exercise() -> None:
        events = summary.changes()
        try:
            first = json.loads((await anext(events)).removeprefix("data: "))
            assert {"summary", "computers", "running", "forecast"} <= first["revisions"].keys()
            assert not counts

            running, duplicate = await asyncio.gather(read("running"), read("running"))
            assert running.status_code == 200
            assert running is duplicate
            assert json.loads(running.body)["facts"]["files"]["studio"][0]["progress"] == 0.25
            assert counts == {"running": 1}
            computers = await read("computers")
            forecast = await read("forecast")
            current_summary = await summary.response()
            assert all(response.status_code == 200 for response in (computers, forecast, current_summary))
            assert counts == {"running": 1, "computers": 1, "forecast": 1}

            with open_db(path) as progress_writer:
                progress_writer.execute(encode_jobs.update().values(progress_json='{"percent_complete":50}'))
            change = json.loads((await anext(events)).removeprefix("data: "))
            assert change["topic"] == "running"
            advanced = json.loads((await read("running")).body)
            assert advanced["revision"] == change["revision"]
            assert advanced["facts"]["files"]["studio"][0]["progress"] == 0.5
            assert await read("computers") is computers
            assert await read("forecast") is forecast
            assert await summary.response() is current_summary
            assert counts == {"running": 2, "computers": 1, "forecast": 1}
        finally:
            await events.aclose()

    async def check() -> None:
        try:
            await exercise()
        finally:
            await summary.finish()

    asyncio.run(check())


def test_a_completed_work_snapshot_can_be_read_during_continuous_changes(database: Path) -> None:
    from threading import Event

    started, changed = Event(), Event()
    input_value = 1

    def collect() -> dict:
        value = input_value
        started.set()
        assert changed.wait(timeout=5)
        return {"count": value}

    async def check() -> None:
        nonlocal input_value
        observer = AppSummaryRead(database, LibraryCalculations(), lambda: (), lambda: {})
        observer.add_topic("computers", collect, lambda _: input_value, include=())
        pending = asyncio.create_task(observer.response(name="computers"))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            input_value = 2
            observer.observe()
            input_value = 3
            observer.observe()
            reconcile = asyncio.create_task(observer.response(name="computers", reconcile=True))
            await asyncio.sleep(0)
            changed.set()
            snapshot = json.loads((await pending).body)
            latest = json.loads((await reconcile).body)
            assert snapshot["facts"]["count"] == 1
            assert latest["facts"]["count"] == 3
            assert latest["revision"] > snapshot["revision"]
        finally:
            changed.set()
            await pending
            await observer.finish()

    asyncio.run(check())


@pytest.mark.parametrize("where", ["observation", "build"])
def test_an_unreadable_forecast_keeps_the_other_topics_live(database: Path, where: str) -> None:
    unreadable = True

    def check_read(stage: str) -> None:
        if unreadable and where == stage:
            raise PermissionError("One manifest could not be read")

    def forecast() -> dict[str, list[object]]:
        check_read("build")
        return {"lined_up": []}

    async def check() -> None:
        nonlocal unreadable
        observer = AppSummaryRead(database, LibraryCalculations(), lambda: (), lambda: {})
        observer.add_topic("forecast", forecast, lambda _: check_read("observation"))
        try:
            observer.observe()
            assert (await observer.response()).status_code == 200
            assert (await observer.response(name="forecast")).status_code == 500
            unreadable = False
            assert (await observer.response(name="forecast")).status_code == 200
        finally:
            await observer.finish()

    asyncio.run(check())


async def _detail_revision(changes: AsyncGenerator[str, None], topic: str) -> int:
    async with asyncio.timeout(3):
        async for line in changes:
            if line.startswith("data: "):
                event = json.loads(line.removeprefix("data: "))
                if event["topic"] == topic:
                    return int(event["revision"])
    raise AssertionError(f"No change for {topic}")


def test_sample_facts_follow_in_memory_preparation_and_missing_clips(
    window_config: MediaforceConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from threading import Event

    from mediaforce.ops.engine_runtime import write_calibration_state as _save_calibration_state
    from mediaforce.tuning.samples import SamplePreparations

    offset = 0.0
    monkeypatch.setattr("mediaforce.web.routes.app_summary.monotonic", lambda: monotonic() + offset)
    monkeypatch.setattr(app_summary, "DETAIL_RETENTION", 30)
    monkeypatch.setattr(app_summary, "DETAIL_PROBE_INTERVAL", 0)
    monkeypatch.setattr(app_summary, "OBSERVATION_INTERVAL", 0)
    preparations = SamplePreparations()
    monkeypatch.setattr("mediaforce.ops.engine_actions.SamplePreparations", lambda: preparations)
    prefix = "tv/Show/Season 1"
    topic = f"sample/{prefix}"
    with open_db(window_config.paths.db_path) as writer:
        _item(writer, f"{prefix}/Show.S01E01.mkv")
    clips = window_config.paths.review_dir / "saved" / "clips"
    clips.mkdir(parents=True)
    original, sample = clips / "original.mp4", clips / "sample.mp4"
    for clip in (original, sample):
        clip.touch()
    _save_calibration_state(window_config, prefix, {
        "mode": "sample",
        "review_pairs": [{
            "source_clip": {"path": "/review-media/saved/clips/original.mp4"},
            "preview_clip": {"path": "/review-media/saved/clips/sample.mp4"},
        }],
    })
    app = create_app(window_config.paths.config_path)
    observer = app.state.summary_read
    read = _route_endpoint(app, "/api/app/facts/{kind}/{prefix:path}", "GET")
    request = Request({"type": "http", "method": "GET"})
    started, finish = Event(), Event()

    def prepare() -> dict[str, Any]:
        started.set()
        assert finish.wait(10)
        return {"ok": True}

    async def check() -> None:
        nonlocal offset
        changes = observer.changes()
        pending = None
        try:
            initial = await read("sample", prefix, request)
            assert (json.loads(initial.body)["facts"]["moments"])
            assert await read("sample", prefix, request) is initial
            offset = 20.0
            head = await read("sample", prefix, Request({"type": "http", "method": "HEAD"}))
            assert head.status_code == 204
            offset = 40.0
            opening = json.loads((await anext(changes)).removeprefix("data: "))
            assert opening["revisions"][topic] == json.loads(initial.body)["revision"]
            assert await read("sample", prefix, request) is initial
            pending = asyncio.create_task(asyncio.to_thread(preparations.run, prefix, prepare))
            assert await asyncio.to_thread(started.wait, 5)
            revision = await _detail_revision(changes, topic)
            preparing = json.loads((await read("sample", prefix, request)).body)
            assert preparing["revision"] == revision
            assert preparing["facts"]["state"] == "preparing_sample"
            finish.set()
            await pending
            await _detail_revision(changes, topic)
            assert json.loads((await read("sample", prefix, request)).body)["facts"]["state"] != "preparing_sample"
            sample.unlink()
            await _detail_revision(changes, topic)
            assert not json.loads((await read("sample", prefix, request)).body)["facts"]["moments"]
            sample.touch()
            await _detail_revision(changes, topic)
            assert json.loads((await read("sample", prefix, request)).body)["facts"]["moments"]
        finally:
            finish.set()
            if pending is not None:
                await pending
            await changes.aclose()
            await observer.finish()

    asyncio.run(check())


def test_completed_picture_check_is_announced_without_a_write(
    window_config: MediaforceConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mediaforce.library import picture_damage

    class Check:
        returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        @staticmethod
        def communicate() -> tuple[bytes, None]:
            return b'{"state":"damaged"}', None

    process = Check()
    monkeypatch.setattr(picture_damage, "_pending", {})
    monkeypatch.setattr(picture_damage, "_results", OrderedDict())
    monkeypatch.setattr(picture_damage.subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(app_summary, "OBSERVATION_INTERVAL", 0)
    prefix = "tv/Show/Season 1"
    path = f"{prefix}/Show.S01E01.mkv"
    with open_db(window_config.paths.db_path) as writer:
        _item(writer, path)
        _encode_job(writer, path, status="needs_attention", host_key="studio")
        writer.execute(encode_jobs.update().values(progress_json=json.dumps({
            "failure_analysis": {"kind": "no_quality_safe_candidate", "item_rel_path": path},
        })))
    app = create_app(window_config.paths.config_path)
    observer = app.state.summary_read
    read = _route_endpoint(app, "/api/app/facts/{kind}/{prefix:path}", "GET")
    request = Request({"type": "http", "method": "GET"})

    async def check() -> None:
        changes = observer.changes()
        try:
            initial = json.loads((await read("item", prefix, request)).body)
            assert initial["facts"]["files"][0]["picture_check"]["state"] == "checking"
            await anext(changes)
            process.returncode = 0
            revision = await _detail_revision(changes, f"item/{prefix}")
            updated = json.loads((await read("item", prefix, request)).body)
            assert updated["revision"] == revision
            assert updated["facts"]["files"][0]["picture_check"]["state"] == "damaged"
        finally:
            await changes.aclose()
            await observer.finish()

    asyncio.run(check())

def test_sample_rechecks_a_staged_file_when_storage_returns(
    window_config: MediaforceConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_summary, "DETAIL_PROBE_INTERVAL", 0)
    monkeypatch.setattr(app_summary, "OBSERVATION_INTERVAL", 0)
    prefix = "tv/Show/Season 1"
    rel_path = f"{prefix}/Show.S01E01.mkv"
    stage = window_config.staging_root_for_host(None) / rel_path
    stage.parent.mkdir(parents=True)
    with open_db(window_config.paths.db_path) as writer:
        item_id = _item(writer, rel_path, status="validated")
        writer.execute(staged_artifacts.insert().values(
            library_item_id=item_id, staging_path=str(stage), updated_at=NOW,
            validation_json='{"passed":true}', validated_at=NOW,
        ))
    app = create_app(window_config.paths.config_path)
    observer = app.state.summary_read
    read = _route_endpoint(app, "/api/app/facts/{kind}/{prefix:path}", "GET")
    request = Request({"type": "http", "method": "GET"})

    async def check() -> None:
        changes = observer.changes()
        try:
            before = json.loads((await read("sample", prefix, request)).body)
            assert before["facts"]["state"] == "finish_blocked"
            await anext(changes)
            stage.write_bytes(b"finished")
            revision = await _detail_revision(changes, f"sample/{prefix}")
            after = json.loads((await read("sample", prefix, request)).body)
            assert after["revision"] == revision
            assert after["facts"]["action"] == "promote_outputs"
        finally:
            await changes.aclose()
            await observer.finish()

    asyncio.run(check())


def test_live_detail_coalesces_progress_without_rounding_away_a_percent(
    window_config: MediaforceConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:

    offset = 0.0
    monkeypatch.setattr("mediaforce.web.app.monotonic", lambda: monotonic() + offset)
    monkeypatch.setattr(app_summary, "OBSERVATION_INTERVAL", 0)
    prefix = "tv/Show/Season 1"
    path = f"{prefix}/Show.S01E01.mkv"
    db_path = window_config.paths.db_path
    with open_db(db_path) as writer:
        _item(writer, path)
        _encode_job(writer, path, status="running", host_key="studio")
        writer.execute(encode_jobs.update().values(progress_json=json.dumps({"percent_complete": 25, "current_item_rel_path": path})))
    app = create_app(window_config.paths.config_path)
    observer = app.state.summary_read
    read = _route_endpoint(app, "/api/app/facts/{kind}/{prefix:path}", "GET")
    request = Request({"type": "http", "method": "GET"})

    async def check() -> None:
        nonlocal offset
        changes = observer.changes()
        try:
            initial = await read("item", prefix, request)
            assert json.loads(initial.body)["facts"]["files"][0]["percent_complete"] == 25
            await anext(changes)
            summary = await observer.response()
            with open_db(db_path) as progress_writer:
                progress_writer.execute(encode_jobs.update().values(progress_json=json.dumps({"percent_complete": 26, "current_item_rel_path": path})))
            assert await read("item", prefix, request) is initial
            offset = DETAIL_PROGRESS_INTERVAL
            revision = await _detail_revision(changes, f"item/{prefix}")
            update = json.loads((await read("item", prefix, request)).body)
            assert update["revision"] == revision
            assert update["facts"]["files"][0]["percent_complete"] == 26
            assert await observer.response() is summary
        finally:
            await changes.aclose()
            await observer.finish()

    asyncio.run(check())



def test_bad_detail_config_leaves_the_other_topics_readable(database: Path) -> None:
    def invalid_config(_: DBClient) -> object:
        raise ValueError("Invalid configuration")

    async def check() -> None:
        observer = AppSummaryRead(database, LibraryCalculations(), lambda: (), lambda: {"queue": "paused"})
        observer.retain_detail("item/title", lambda: {}, invalid_config)
        changes = observer.changes()
        try:
            opening = json.loads((await anext(changes)).removeprefix("data: "))
            assert "summary" in opening["revisions"]
            assert (await observer.response(name="item/title")).status_code == 500
            assert json.loads((await observer.response()).body)["facts"]["queue"] == "paused"
        finally:
            await changes.aclose()
            await observer.finish()

    asyncio.run(check())


def test_detail_reuses_facts_when_publish_only_retries(window_config: MediaforceConfig) -> None:
    prefix = "tv/Show/Season 1"
    other = "tv/Other Show/Season 1"
    db_path = window_config.paths.db_path
    def validation(retry_after: int) -> str:
        return json.dumps({"passed": True, "automatic_publish": {
            "state": "waiting", "reason": "Waiting for storage", "retry_after": retry_after,
        }})

    stages = {}
    with open_db(db_path) as fixture_db:
        for title in (prefix, other):
            rel_path = f"{title}/Episode.mkv"
            stages[title] = _item(fixture_db, rel_path, status="validated")
            stage = window_config.staging_root_for_host(None) / rel_path
            stage.parent.mkdir(parents=True)
            stage.write_bytes(b"finished")
            fixture_db.execute(staged_artifacts.insert().values(
                library_item_id=stages[title], staging_path=str(stage), updated_at=NOW,
                validation_json=validation(10), validated_at=NOW,
            ))
    app = create_app(window_config.paths.config_path)
    observer = app.state.summary_read
    read = _route_endpoint(app, "/api/app/facts/{kind}/{prefix:path}", "GET")
    request = Request({"type": "http", "method": "GET"})

    async def check() -> None:
        try:
            item = await read("item", prefix, request)
            sample = await read("sample", prefix, request)
            assert item.status_code == sample.status_code == 200
            with open_db(db_path) as writer:
                writer.execute(staged_artifacts.update().where(
                    staged_artifacts.c.library_item_id == stages[other],
                ).values(validation_json='{"passed":false}', updated_at="later"))
                writer.execute(staged_artifacts.update().where(
                    staged_artifacts.c.library_item_id == stages[prefix],
                ).values(validation_json=validation(40), updated_at="later"))
            assert await read("item", prefix, request) is item
            assert await read("sample", prefix, request) is sample
            with open_db(db_path) as writer:
                writer.execute(staged_artifacts.update().where(
                    staged_artifacts.c.library_item_id == stages[prefix],
                ).values(validation_json='{"passed":false}', updated_at="later"))
            assert (await read("item", prefix, request)).headers["X-Mediaforce-Revision"] != item.headers["X-Mediaforce-Revision"]
            assert (await read("sample", prefix, request)).headers["X-Mediaforce-Revision"] != sample.headers["X-Mediaforce-Revision"]
        finally:
            await observer.finish()

    asyncio.run(check())
