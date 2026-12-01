import asyncio
import json
import os
import tomllib
from time import monotonic, sleep
from collections.abc import Iterator
from contextlib import contextmanager
import base64
from fractions import Fraction
from http import HTTPStatus
from wsgiref.simple_server import make_server
from wsgiref.types import WSGIEnvironment, StartResponse
from pathlib import Path
from threading import Thread, Timer
from typing import Any
from unittest.mock import patch

import av
import pytest
from fastapi import FastAPI
from sqlalchemy import update

from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import open_db
from mediaforce.core.db_tables import encode_jobs, library_items
from mediaforce.core.utils import content_version_fingerprint, file_fingerprint
from mediaforce.library.candidate_selection import encode_candidate_decisions
from mediaforce.library.workflow_state import build_folder_workflow_state
from mediaforce.library.service_keys import KeyStore
from mediaforce.web.runtime.app_item import item_payload
from mediaforce.web.runtime.file_encode_outcomes import file_encode_outcomes
from mediaforce.library import picture_damage
from mediaforce.library.picture_damage import PictureCheck, check_picture
from mediaforce.web.runtime.replace_original import replace_original
from mediaforce.web.runtime.size_exception import decide_size_exception
from mediaforce.library.replacement_state import replacements_needing_attention
from test_app_item import NOW, SEASON, _episode, config  # noqa: F401
import test_scanner_runtime
from mediaforce.library.scanner import scan_library
from test_app_window import _item
from test_app_settings_computers import _endpoint
from test_app_settings_library import _json_request, library_app  # noqa: F401


@contextmanager
def file_server(service: str, path: Path, *, record_missing: bool = False, removal_delay: float = 0,
                folder: str = "/media/Show/Season 1", fail_first_search: bool = True, changed_record: bool = False, tracked: bool = True,
                invalid_inventory: bool = False, stale_scan: bool = False) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    tv = service == "sonarr"
    resource = "episodefile" if tv else "moviefile"
    file = {"id": 41, "size": path.stat().st_size, "path": f"{folder}/{path.name}"}
    answers = {
        "rootfolder": [{"path": "/media"}],
        ("series" if tv else "movie"): [{"id": 35, "path": "/media/Show"}],
        f"{resource}?{'seriesId' if tv else 'movieId'}=35": [file],
        "episode?episodeFileId=41": [{"id": episode, "episodeFileId": 41, "seriesId": 35} for episode in (10, 11)],
        f"{resource}/41": {**file, "path": "/media/Show/Different.mkv"} if changed_record else file,
    }
    if not tracked:
        answers["moviefile?movieId=35"] = []
    if invalid_inventory:
        answers["moviefile?movieId=35"] = {}
    if record_missing:
        del answers[f"{resource}/41"]
    searches: list[dict[str, Any]] = []

    def handle(env: WSGIEnvironment, start: StartResponse) -> list[bytes]:
        resource_path = env["PATH_INFO"].removeprefix("/base/api/v3/")
        if env["QUERY_STRING"]:
            resource_path += "?" + env["QUERY_STRING"]
        data = None
        status = HTTPStatus.OK
        if env.get("HTTP_X_API_KEY") != "fixture":
            status = HTTPStatus.UNAUTHORIZED
        elif env["REQUEST_METHOD"] == "GET":
            data = answers.get(resource_path)
            if data is None:
                status = HTTPStatus.NOT_FOUND
        elif env["REQUEST_METHOD"] == "DELETE" and resource_path == f"{resource}/41" and path.exists():
            # A network share can show the removal a moment after the service answers.
            Timer(removal_delay, path.unlink).start()
            del answers[resource_path]
            answers[f"{resource}?{'seriesId' if tv else 'movieId'}=35"] = []
        elif env["REQUEST_METHOD"] == "POST" and resource_path == "command":
            command = json.loads(env["wsgi.input"].read(int(env["CONTENT_LENGTH"])))
            searches.append(command)
            if command["name"] == "RescanMovie" and (not tracked or not path.exists()):
                answers["moviefile?movieId=35"] = [file] if stale_scan else []
                answers["command/93"] = {"status": "completed"}
            status = HTTPStatus.SERVICE_UNAVAILABLE if fail_first_search and len(searches) == 1 else HTTPStatus.CREATED
            data = {"id": 93}
        else:
            status = HTTPStatus.NOT_FOUND
        start(f"{status.value} {status.phrase}", [("Content-Type", "application/json")])
        return [json.dumps(data).encode()]

    with make_server("127.0.0.1", 0, handle) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/base", searches
        finally:
            server.shutdown()
            thread.join()


def _use_compression_defaults(config: MediaforceConfig) -> None:
    with (Path(__file__).parent / "fixtures" / "defaults.toml").open("rb") as fixture:
        defaults = tomllib.load(fixture)
    for section in ("video", "audio", "subtitle", "planning"):
        config.raw[section] = defaults[section]
    config.raw["media"]["output_container"] = defaults["media"]["output_container"]


@pytest.mark.parametrize("service", ["sonarr", "radarr"])
def test_replace_retries_only_the_search_and_releases_the_old_encode_hold(
        config: MediaforceConfig, tmp_path: Path, key_store: KeyStore, service: str,
) -> None:
    _use_compression_defaults(config)
    config.raw["media"]["libraries"][0]["type"] = "tv" if service == "sonarr" else "movie"
    config.raw["media"]["libraries"][0]["availability"] = "production"
    rel = f"{SEASON}/Show.S01E01.mkv"
    path = tmp_path / rel
    with open_db(config.paths.db_path) as connection:
        item_id = _episode(connection, tmp_path, 1, size=900)
        fingerprint = content_version_fingerprint(path, path.stat())
        connection.execute(update(library_items).values(fingerprint=file_fingerprint(path, path.stat(), 100),
                                                        content_version_fingerprint=fingerprint, duration_seconds=100))
        connection.execute(encode_jobs.insert().values(
            job_id="old", prefix=rel, manifest_path="", status="needs_attention", host_json="{}",
            created_at=NOW, updated_at=NOW, error="no_quality_safe_candidate",
            progress_json=json.dumps({"failure_analysis": {"kind": "quality_floor_size_conflict"}}),
        ))

    def file_facts() -> dict[str, Any]:
        facts = item_payload(config, rel, sound=lambda _: None)
        assert facts
        return facts["files"][0]

    def replace(sent: str = fingerprint, *, search_only: bool = False) -> dict[str, Any]:
        offer = replace_original(config, rel, item_id, sent, key_store, confirmation=None, search_only=search_only)
        if not offer.get("confirmation"):
            return offer
        return replace_original(config, rel, item_id, sent, key_store, confirmation=offer["confirmation"], search_only=search_only)

    first = file_facts()
    assert first["replace_fingerprint"] is None
    assert first["picture_check"]["state"] == "checking"
    deadline = monotonic() + 5
    while (check := file_facts()["picture_check"])["state"] == "checking" and monotonic() < deadline:
        sleep(0.01)
    assert check["state"] == "damaged"
    assert file_facts()["replace_fingerprint"] == fingerprint
    assert "Settings" in replace()["message"]
    key_store.write(service, "fixture")
    with file_server(service, path, record_missing=True) as (address, searches):
        config.raw["metadata"] = {service: {"base_url": address}}
        assert not replace()["ok"] and path.exists() and not searches
        assert file_facts()["replacement"] is None
    with file_server(service, path, removal_delay=0.6) as (address, searches):
        config.raw["metadata"] = {service: {"base_url": address}}
        with patch("mediaforce.web.runtime.app_item.current_picture_check", return_value=PictureCheck("checked")):
            assert file_facts()["replace_fingerprint"] is None
            with patch("mediaforce.web.runtime.replace_original.FileService.find_file") as lookup:
                assert not replace()["ok"] and path.exists() and not searches
                lookup.assert_not_called()
        assert not replace("stale")["ok"]
        with patch("mediaforce.web.runtime.replace_original.check_picture", return_value=PictureCheck("checked")):
            assert not replace()["ok"] and path.exists() and not searches
        preview = replace_original(config, rel, item_id, fingerprint, key_store, confirmation=None)
        assert path.name in preview["target"] and path.exists()
        assert not replace_original(config, rel, item_id, fingerprint, key_store, confirmation="another-file")["ok"]
        assert path.exists()
        assert not replace()["ok"]
        assert not path.exists() and file_facts()["replacement"] == "deleted"
        with open_db(config.paths.db_path) as connection:
            assert replacements_needing_attention(connection) == [{"path": rel, "state": "deleted"}]
        assert replace(search_only=True)["ok"] and replace()["ok"]
        assert file_facts()["replacement"] == "searched"
        expected = {"name": "EpisodeSearch", "episodeIds": [10, 11]} if service == "sonarr" else {"name": "MoviesSearch", "movieIds": [35]}
        assert searches == [expected, expected]
        assert replace(search_only=True)["ok"] and searches == [expected] * 3
        with open_db(config.paths.db_path) as connection:
            assert not replacements_needing_attention(connection)

    path.write_bytes(b"N" * 900)
    probe = test_scanner_runtime.ScannerRuntimeTests._successful_probe_summary()
    with open_db(config.paths.db_path) as connection, patch("mediaforce.library.scanner.probe_media", return_value=probe):
        scan_library(connection, config, work_window_check=lambda: None)
        assert replacements_needing_attention(connection) == [{"path": rel, "state": "returned_damaged"}]
    assert file_facts()["replacement"] == "returned_damaged"

    path.write_bytes(b"new copy")
    with open_db(config.paths.db_path) as connection, patch("mediaforce.library.scanner.probe_media", return_value=probe):
        assert scan_library(connection, config, work_window_check=lambda: None).reprobed == 1
    fresh = file_facts()
    with open_db(config.paths.db_path) as connection:
        outcomes = file_encode_outcomes(connection, {item_id: rel}, config=config)
        assert not replacements_needing_attention(connection)
        assert not build_folder_workflow_state(connection, SEASON).needs_owner
    assert item_id not in outcomes
    assert fresh["replace_fingerprint"] is None and fresh["replacement"] is None and fresh["picture_check"] is None


@pytest.mark.parametrize("purpose", ["add_beside", "retry_untracked", "invalid_inventory", "stale_scan", "remove_extra", "different_service_file"])
def test_extras_only_choices_find_the_movie_and_keep_its_normal_compression_settings(
        config: MediaforceConfig, tmp_path: Path, key_store: KeyStore, purpose: str,
) -> None:
    _use_compression_defaults(config)
    config.raw["media"]["libraries"][0].update(type="movie", availability="production")
    title = "tv/Show"
    retry = purpose == "retry_untracked"
    rel = f"{title}/Featurettes/Concert.mkv" if retry else f"{title}/Show BONUS Concert.mkv"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    path.write_bytes(b"concert")
    fingerprint = content_version_fingerprint(path, path.stat())
    with open_db(config.paths.db_path) as connection:
        item_id = _item(connection, rel, size=path.stat().st_size)
        connection.execute(update(library_items).values(source_path=str(path), content_version_fingerprint=fingerprint,
                                                       fingerprint=file_fingerprint(path, path.stat(), None)))
    key_store.write("radarr", "fixture")

    def choose(confirmation: str | None = None, *, search_only: bool = False) -> dict[str, Any]:
        return replace_original(config, rel, item_id, fingerprint, key_store, confirmation=confirmation, search_only=search_only,
                                purpose="remove_extra" if purpose in {"remove_extra", "different_service_file"} else "add_beside")

    film = tmp_path / title / "Show.mkv"
    kept = path if retry else path.parent / "Extras" / path.name
    if purpose == "different_service_file":
        with file_server("radarr", path, folder="/media/Show", changed_record=True) as (address, commands):
            config.raw["metadata"] = {"radarr": {"base_url": address}}
            assert not choose(choose()["confirmation"])["ok"] and path.is_file() and commands == []
        return
    if purpose == "invalid_inventory":
        with file_server("radarr", path, folder="/media/Show", invalid_inventory=True) as (address, commands):
            config.raw["metadata"] = {"radarr": {"base_url": address}}
            assert not choose()["ok"] and path.is_file() and commands == []
        return
    with file_server("radarr", path, folder="/media/Show", fail_first_search=retry, tracked=not retry and purpose != "stale_scan",
                     stale_scan=purpose == "stale_scan") as (address, commands):
        config.raw["metadata"] = {"radarr": {"base_url": address}}
        page = item_payload(config, title, sound=lambda _: None)
        assert page and page["missing_movie"] == "extras_only" and page["files"][0]["extra_fingerprint"] == fingerprint
        if purpose == "stale_scan":
            assert not choose()["ok"] and kept.read_bytes() == b"concert"
            assert commands == [{"name": "RescanMovie", "movieId": 35}]
            return
        if purpose == "remove_extra":
            offer = choose()
            token = offer["confirmation"]
            assert path.name in offer["target"] and address in offer["target"] and path.is_file() and commands == []
            assert not choose("wrong")["ok"]
            sibling = path.with_name("Show Bonus Interview.mkv")
            sibling.write_bytes(b"interview")
            refusal = choose(token)
            assert not refusal["ok"] and sibling.name in refusal["message"] and path.is_file() and commands == []
            sibling_rel = f"{title}/{sibling.name}"
            sibling_version = content_version_fingerprint(sibling, sibling.stat())
            with open_db(config.paths.db_path) as connection:
                sibling_id = _item(connection, sibling_rel, size=sibling.stat().st_size)
                connection.execute(update(library_items).where(library_items.c.id == sibling_id).values(
                    source_path=str(sibling), content_version_fingerprint=sibling_version, fingerprint=file_fingerprint(sibling, sibling.stat(), None)))
            beside = replace_original(config, sibling_rel, sibling_id, sibling_version, key_store, confirmation=None, purpose="add_beside")
            assert not beside["ok"] and path.name in beside["message"] and commands == []
            assert (path.parent / "Extras" / sibling.name).read_bytes() == b"interview"
            film.write_bytes(b"movie already here")
            assert not choose(token)["ok"] and path.is_file() and commands == []
            film.unlink()
            assert choose(token)["ok"]
            assert not path.exists() and not kept.exists()
        else:
            assert choose()["ok"] and kept.read_bytes() == b"concert"
            assert commands[:-1] == [{"name": "RescanMovie", "movieId": 35}] * (2 if retry else 1)
            requested = item_payload(config, title, sound=lambda _: None)
            assert requested and requested["missing_movie"] == "movie_requested"
            assert choose(search_only=True)["ok"] and commands[-2:] == [{"name": "MoviesSearch", "movieIds": [35]}] * 2
        assert commands[-1] == {"name": "MoviesSearch", "movieIds": [35]}

    film.write_bytes(b"movie arrived")
    probe = test_scanner_runtime.ScannerRuntimeTests._successful_probe_summary()
    with open_db(config.paths.db_path) as connection, patch("mediaforce.library.scanner.probe_media", return_value=probe):
        scan_library(connection, config, work_window_check=lambda: None)
        included = {decision.row["rel_path"] for decision in encode_candidate_decisions(connection, config, prefixes=[title])
                    if decision.production_included}
    assert included == {f"{title}/Show.mkv"}
    page = item_payload(config, title, sound=lambda _: None)
    assert page and not page["missing_movie"] and not any(f["extra_fingerprint"] for f in page["files"])
    assert {f["name"] for f in page["files"]} == {film.name, kept.name if purpose != "remove_extra" else "Show Bonus Interview.mkv"}


def test_keep_after_an_unsuccessful_size_search_settles_only_the_named_episode(config: MediaforceConfig, tmp_path: Path) -> None:
    with open_db(config.paths.db_path) as connection:
        ids = [_episode(connection, tmp_path, n, size=80) for n in (1, 2)]
        paths = [f"{SEASON}/Show.S01E{n:02d}.mkv" for n in (1, 2)]
        manifest = tmp_path / "job.json"
        manifest.write_text(json.dumps({"items": [{"library_item_id": i, "rel_path": p} for i, p in zip(ids, paths, strict=True)]}))
        connection.execute(encode_jobs.insert().values(
            job_id="search", job_kind="shard", prefix=SEASON, manifest_path=str(manifest), manifest_indexes_json="[1]",
            status="needs_attention", created_at=NOW, updated_at=NOW, host_json="{}",
            progress_json=json.dumps({"failure_detail": "no_quality_safe_candidate"}),
        ))
    with patch("mediaforce.web.runtime.app_item.current_picture_check", return_value=PictureCheck("checked")):
        facts = item_payload(config, SEASON, sound=lambda _: None)
    assert facts
    first, second = facts["files"]
    assert first["wait_reason"] is None
    job_id = second["wait_reason"]["size_search_job"]
    with open_db(config.paths.db_path) as connection:
        assert not decide_size_exception(connection, job_id, allow=True, now_iso=lambda: NOW, sync_parent=lambda *_: None)["ok"]
        assert decide_size_exception(connection, job_id, allow=False, now_iso=lambda: NOW, sync_parent=lambda *_: None)["ok"]
    updated = item_payload(config, SEASON, sound=lambda _: None)
    assert updated
    assert updated["files"][0] == first
    assert updated["files"][1]["stage"] == "kept_original"
    assert not updated["files"][1]["needs_file_decision"]
    assert all((tmp_path / path).exists() for path in paths)


def test_replacement_needs_local_confirmation_before_contacting_the_service(library_app: tuple[FastAPI, Path]) -> None:
    app, _ = library_app
    beside = _endpoint(app, "/api/folders/{prefix:path}/add-movie-beside/{item_id}", "POST")
    route = _endpoint(app, "/api/folders/{prefix:path}/replace-damaged/{item_id}", "POST")
    with patch("mediaforce.web.routes.folders.replace_original") as action:
        assert asyncio.run(route("tv/Show", 1, _json_request({"confirmed": False}))).status_code == 400
        request = _json_request({"confirmed": True}, {"host": "elsewhere.example"})
        assert asyncio.run(route("tv/Show", 1, request)).status_code == 403
        assert asyncio.run(beside("tv/Show", 1, _json_request({}, {"host": "elsewhere.example"}))).status_code == 403
        action.assert_not_called()
        action.return_value = {"ok": True}
        preview = _json_request({"preview": True, "remove_extra": True, "fingerprint": "extra"})
        assert asyncio.run(route("movies/Show/Bonus.mkv", 2, preview)).status_code == 200
        assert action.call_args.kwargs["purpose"] == "remove_extra" and action.call_args.kwargs["confirmation"] is None
        again = _json_request({"search_only": True, "fingerprint": "extra"})
        assert asyncio.run(beside("movies/Show/Bonus.mkv", 2, again)).status_code == 200
        assert action.call_args.kwargs["purpose"] == "add_beside" and action.call_args.kwargs["search_only"]


def test_short_matroska_video_is_detected_even_when_the_audio_reaches_the_end(tmp_path: Path) -> None:
    path = tmp_path / "episode.mkv"
    vp8_frame = base64.b64decode("MAEAnQEqAQABAA7A/iWkAANwAAAAAA==")
    with av.open(str(path), "w") as output:
        video = output.add_mux_stream("vp8", width=1, height=1, rate=1)
        audio = output.add_mux_stream("pcm_s16le", rate=8000, channels=1)
        for seconds in (0, 45, 90):
            for stream, data in ((video, vp8_frame), (audio, bytes(100))):
                packet = av.Packet(data)
                packet.stream = stream
                packet.time_base = Fraction(1, 1)
                packet.pts = packet.dts = seconds
                packet.duration = 1
                output.mux(packet)
    assert check_picture(path, 91).state == "checked"
    with av.open(str(path)) as source:
        last_video_block = max(packet.pos for packet in source.demux(video=0) if packet.pos is not None)
    with path.open("r+b") as damaged:
        damaged.seek(last_video_block)
        damaged.write(bytes([0x82]))
    result = check_picture(path, 91)
    assert result.state == "damaged"
    assert result.stops_at == pytest.approx(46, abs=1)
    assert result.duration == pytest.approx(91, abs=1)


def test_stalled_original_check_releases_its_slot_and_leaves_the_picture_unverified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "stalled.mkv"
    os.mkfifo(source)
    fingerprint = file_fingerprint(source, source.stat(), 91)
    monkeypatch.setattr(picture_damage, "_CHECK_TIMEOUT_SECONDS", 1)
    assert picture_damage.current_picture_check(source, 91, fingerprint, fingerprint).state == "checking"
    deadline = monotonic() + 10
    while (check := picture_damage.current_picture_check(source, 91, fingerprint, fingerprint)).state == "checking" and monotonic() < deadline:
        sleep(0.05)
    assert check.state == "unavailable"
