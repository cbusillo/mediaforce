from __future__ import annotations

import plistlib
import shutil
import sqlite3
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from mediaforce.core.db import open_db
from mediaforce.encoding.delivery_lock import delivery_lock
from mediaforce.encoding.encode_queue import load_queue_state, save_encode_job, save_queue_state
from mediaforce.library.background_work import background_work_is_paused, load_background_work_state
from mediaforce.ops import controller_deploy as deploy
from mediaforce.ops.login_item import LoginItemPaths, render_login_item_plist
from mediaforce.ops.runtime_install import read_update_intent, retain_deploy_stage, retained_deploy_stage
from mediaforce.ops.service_settings import move_release_settings
from mediaforce.web.runtime.queue_actions import resume_encode_queue_action


class FakeServer:
    """The running server's API as the update sees it, and launchd."""

    def __init__(self, update: deploy.AppUpdate) -> None:
        self.update = update
        self.running_encodes = 0
        self.failing_build: str | None = None
        self.answering_build: str | None = None
        self.launchctl: list[list[str]] = []

    def api(self, _base: str, route: str, *, post: bool = False) -> dict[str, Any]:
        _ = post
        if route.startswith("/api/dashboard?"):
            return {"encode_queue": {"running_count": self.running_encodes},
                    "calibration_queue": {"sample": {"running_count": 0, "running": []},
                        "full": {"running_count": 0, "running": []}}}
        build = deploy.bundle_build(self.update.app)
        if route == "/api/dashboard/scan-job" and build == self.failing_build:
            raise OSError("connection refused")
        server = {"build": self.answering_build or build, "database": str(self.update.config.paths.db_path.resolve())}
        return {"counts": {"pending_encode": 4, "unfinished_scan_rows": 0, "active_evidence": 0}, "server": server}

    def run(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        self.launchctl.append(command[1:])
        return subprocess.CompletedProcess(command, 1 if command[1] == "print" else 0, "", "")


Update = tuple[deploy.AppUpdate, FakeServer]


@pytest.fixture
def update(tmp_path: Path) -> Iterator[Update]:
    support = tmp_path / "Application Support %20"
    config = tmp_path / "config.toml"
    config.write_text(
        f'[state]\ndb_path = "{support}/library.sqlite3"\nrun_manifest_dir = "{support}/runs"\n'
        f'web_state_dir = "{support}/web"\n[media]\nsource_roots = {{}}\n'
    )
    support.mkdir()
    with open_db(support / "library.sqlite3") as connection:
        save_queue_state(connection, {**load_queue_state(connection), "is_paused": True, "updated_at": "then"})
    app = _app(tmp_path / "Applications/Mediaforce.app", build="1", code=b"old app")
    item = LoginItemPaths(app, tmp_path / "home", config)
    item.plist.parent.mkdir(parents=True)
    item.plist.write_bytes(render_login_item_plist(item))
    update = deploy.AppUpdate(config, app, tmp_path / "home")
    server = FakeServer(update)
    with patch.object(deploy, "_api", server.api), \
            patch.object(deploy, "_run_command", server.run), patch("mediaforce.ops.login_item._run_command", server.run), \
            patch.object(deploy, "_verify_signed_bundle"), patch.object(deploy, "_listener_is_closed", return_value=True), \
            patch.object(deploy, "_copy_app", lambda source, target: shutil.copytree(source, target, symlinks=True)), \
            patch.object(deploy, "require_storage_admission"), patch.object(deploy.time, "sleep"), \
            patch("mediaforce.ops.login_item._require_supported_platform"):
        yield update, server


def _app(path: Path, *, build: str, code: bytes, **identity: object) -> Path:
    (path / "Contents/MacOS").mkdir(parents=True)
    (path / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleVersion": build, **identity}))
    (path / "Contents/MacOS/Mediaforce").write_bytes(code)
    (path / "Contents/MacOS/mediaforce-server").write_text("#!/bin/sh\n")
    return path


def _install(update: deploy.AppUpdate, *, build: str) -> None:
    """What Sparkle's installer does: the same path now holds the new build."""
    shutil.rmtree(update.app)
    _app(update.app, build=build, code=b"new app")


def _intent(update: deploy.AppUpdate) -> dict[str, Any]:
    intent = read_update_intent(update.support)
    assert intent is not None
    return intent


def _phase(update: deploy.AppUpdate) -> str | None:
    intent = read_update_intent(update.support)
    return None if intent is None else str(intent["phase"])


def _work(update: deploy.AppUpdate) -> tuple[bool, bool, bool]:
    """The saved encode and background pauses a person set, and whether background work is held now."""
    with open_db(update.config.paths.db_path) as connection:
        return (bool(load_queue_state(connection)["is_paused"]), bool(load_background_work_state(connection)["is_paused"]),
                background_work_is_paused(connection))


def test_update_holds_new_background_work_and_prepares_after_the_last_file(update: Update) -> None:
    app_update, server = update
    server.running_encodes = 1
    deploy.prepare_update(app_update, "2")
    assert _phase(app_update) == "draining" and _work(app_update) == (True, False, True) and server.launchctl == []
    resumed = resume_encode_queue_action(connection_factory=lambda: open_db(app_update.config.paths.db_path),
                                         config=app_update.config, now_iso=lambda: "now")
    assert resumed["ok"] is False
    server.running_encodes = 0
    deploy.prepare_update(app_update, "2")
    assert _phase(app_update) == "prepared" and server.launchctl[-1][0] == "disable"


def test_running_episode_missing_from_the_dashboard_stays_protected_across_polls(update: Update) -> None:
    app_update, server = update
    episode = {"job_id": "original", "job_kind": "shard", "prefix": "tv/show", "status": "running",
               "manifest_path": "episode.json", "created_at": "now", "updated_at": "now"}
    with open_db(app_update.config.paths.db_path) as db:
        save_encode_job(db, episode)
    deploy.prepare_update(app_update, "2")
    with open_db(app_update.config.paths.db_path) as db:
        save_encode_job(db, {**episode, "status": "completed"})
        save_encode_job(db, {**episode, "job_id": "later"})
    deploy.prepare_update(app_update, "2")
    assert _intent(app_update)["original_encodes"] == ["original"] and server.launchctl == []


def test_publication_holding_its_lock_keeps_the_old_server_running(update: Update) -> None:
    app_update, server = update
    (app_update.support / "delivery-locks").mkdir()
    (app_update.support / "delivery-locks/7.lock").touch()
    holding, done = threading.Event(), threading.Event()

    def publish() -> None:
        with delivery_lock(app_update.config.paths.db_path, 7):
            holding.set()
            done.wait(10)

    publisher = threading.Thread(target=publish)
    publisher.start()
    holding.wait(10)
    deploy.prepare_update(app_update, "2")
    assert _phase(app_update) != "prepared" and server.launchctl == []
    done.set()
    publisher.join()
    deploy.prepare_update(app_update, "2")
    assert _phase(app_update) == "prepared"


def test_encode_claimed_before_hold_is_not_interrupted(update: Update) -> None:
    app_update, server = update
    save = deploy._write_intent

    def claim_before_hold(support: Path, intent: dict[str, Any]) -> None:
        server.running_encodes = 1
        save(support, intent)

    with patch.object(deploy, "_write_intent", side_effect=claim_before_hold):
        deploy.prepare_update(app_update, "2")
    assert server.launchctl == [] and _phase(app_update) is None


def test_failed_idle_recheck_releases_only_the_temporary_hold(update: Update) -> None:
    app_update, server = update

    def unavailable_under_hold(base: str, route: str) -> dict[str, Any]:
        if _phase(app_update) == "draining":
            raise TimeoutError("cannot verify idle")
        return server.api(base, route)

    with patch.object(deploy, "_api", side_effect=unavailable_under_hold), pytest.raises(TimeoutError):
        deploy.prepare_update(app_update, "2")
    assert _phase(app_update) is None and server.launchctl == []


@pytest.mark.parametrize("worker_counts", [True, False], ids=["scan-worker", "earlier-server"])
def test_update_waits_for_scan_after_its_database_row_finishes(update: Update, worker_counts: bool) -> None:
    app_update, server = update
    def scan_refreshing_metadata(base: str, route: str) -> dict[str, Any]:
        response = server.api(base, route)
        if worker_counts and route == "/api/release/work":
            response["running_scan_passes"] = 1
        if not worker_counts and route.startswith("/api/dashboard?"):
            response["scan_job"] = {"status": "running"}
        return response

    with patch.object(deploy, "_api", side_effect=scan_refreshing_metadata):
        deploy.prepare_update(app_update, "2")
    assert server.launchctl == []


def test_quiet_server_saves_complete_old_pair_before_sparkle_may_install(update: Update) -> None:
    app_update, server = update
    deploy.prepare_update(app_update, "2")
    stage = Path(_intent(app_update)["stage"])
    assert (stage / "Mediaforce.app/Contents/MacOS/Mediaforce").read_bytes() == b"old app"
    assert (stage / "launch-item.before.plist").read_bytes() == app_update.paths.plist.read_bytes()
    with sqlite3.connect(stage / "before.sqlite") as saved:
        assert saved.execute("pragma quick_check").fetchall() == [("ok",)]
    assert retained_deploy_stage(app_update.support) == stage and server.launchctl[-1][0] == "disable"
    with pytest.raises(deploy.UpdateRefused):
        deploy.require_update_startup_allowed(app_update.config.paths.db_path, app_update.app)


def test_recovery_registration_must_succeed_before_service_stop(update: Update) -> None:
    app_update, server = update
    service = deploy._launch_target(app_update.paths.label)

    def refuse_bootstrap(command: list[str]) -> subprocess.CompletedProcess[str]:
        if command[1] == "bootstrap":
            return subprocess.CompletedProcess(command, 1, "", "registration failed")
        return server.run(command)

    with patch.object(deploy, "_run_command", side_effect=refuse_bootstrap), pytest.raises(deploy.LoginItemError):
        deploy.prepare_update(app_update, "2")
    deploy.require_update_startup_allowed(app_update.config.paths.db_path, app_update.app)
    assert ["bootout", service] not in server.launchctl and ["disable", service] not in server.launchctl


def test_login_during_app_backup_restarts_the_registered_old_service(update: Update) -> None:
    app_update, server = update
    with patch.object(deploy, "_copy_app", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        deploy.prepare_update(app_update, "2")
    service = deploy._launch_target(app_update.paths.label)
    saved = Path(_intent(app_update)["stage"]) / "launch-item.before.plist"
    assert saved.read_bytes() == app_update.paths.plist.read_bytes()
    server.launchctl.clear()

    def after_login(command: list[str]) -> subprocess.CompletedProcess[str]:
        if command[1:] == ["print", service]:
            return subprocess.CompletedProcess(command, 0, "registered", "")
        return server.run(command)

    with patch.object(deploy, "_run_command", side_effect=after_login):
        deploy.reconcile_update(app_update)
    assert ["kickstart", service] in server.launchctl and _phase(app_update) is None
    assert list(app_update.paths.plist.parent.iterdir()) == [app_update.paths.plist]


def test_recovery_item_cleanup_failure_does_not_roll_back_a_validated_build(update: Update) -> None:
    app_update, _ = update
    deploy.prepare_update(app_update, "2")
    _install(app_update, build="2")
    with patch.object(deploy, "unload_login_item", side_effect=deploy.LoginItemError("busy")):
        assert deploy.reconcile_update(app_update) == "updated"
    assert _phase(app_update) is None and not _work(app_update)[2]
    deploy.reconcile_update(app_update)
    assert list(app_update.paths.plist.parent.iterdir()) == [app_update.paths.plist]


def test_newer_offer_while_prepared_reuses_the_saved_pair(update: Update) -> None:
    app_update, server = update
    deploy.prepare_update(app_update, "2")
    stage, calls = _intent(app_update)["stage"], len(server.launchctl)
    deploy.prepare_update(app_update, "3")
    assert _intent(app_update)["to"] == "3" and _intent(app_update)["stage"] == stage and len(server.launchctl) == calls
    _install(app_update, build="3")
    assert deploy.reconcile_update(app_update) == "updated" and _phase(app_update) is None


@pytest.mark.parametrize("interrupted", [False, True])
def test_failure_before_replacement_restarts_unchanged_old_service(update: Update, interrupted: bool) -> None:
    app_update, server = update
    previous = app_update.support / "deployments/earlier"
    retain_deploy_stage(app_update.support, previous)
    saved_plist = app_update.paths.plist.read_bytes()
    failure = KeyboardInterrupt if interrupted else RuntimeError
    with patch.object(deploy, "backup_database", side_effect=failure("disk")), pytest.raises(failure):
        deploy.prepare_update(app_update, "2")
    if interrupted:
        # A quit or reboot mid-save leaves the record; the next launch backs out from it.
        assert _phase(app_update) == "saving"
        deploy.reconcile_update(app_update)
    assert retained_deploy_stage(app_update.support) == previous
    assert app_update.paths.plist.read_bytes() == saved_plist
    assert ["kickstart", deploy._launch_target(app_update.paths.label)] in server.launchctl
    assert _work(app_update) == (True, False, False) and _phase(app_update) is None


def test_failed_restart_keeps_the_original_cause(update: Update) -> None:
    app_update, server = update
    server.failing_build = "1"
    with patch.object(deploy, "backup_database", side_effect=RuntimeError("disk full")), \
            patch.object(deploy, "DEFAULT_STARTUP_TIMEOUT", 0), pytest.raises(RuntimeError, match="disk full"):
        deploy.prepare_update(app_update, "2")


def test_failed_candidate_rolls_back_on_its_own_to_the_matching_old_pair(update: Update) -> None:
    app_update, server = update
    deploy.prepare_update(app_update, "2")
    saved_plist = app_update.paths.plist.read_bytes()
    _install(app_update, build="2")
    server.failing_build = "2"
    with sqlite3.connect(app_update.config.paths.db_path) as migrated:
        migrated.execute("create table candidate_migration (id integer)")
    with patch.object(deploy, "DEFAULT_STARTUP_TIMEOUT", 0):
        assert deploy.reconcile_update(app_update) == "rolled back"
    assert (app_update.app / "Contents/MacOS/Mediaforce").read_bytes() == b"old app"
    assert app_update.paths.plist.read_bytes() == saved_plist
    with sqlite3.connect(app_update.config.paths.db_path) as restored:
        assert not restored.execute("select name from sqlite_master where name = 'candidate_migration'").fetchall()
    stage = retained_deploy_stage(app_update.support)
    assert stage is not None
    failed, = stage.glob("failed-*")
    assert (failed / "Mediaforce.app/Contents/MacOS/Mediaforce").read_bytes() == b"new app"
    assert _work(app_update) == (True, False, False) and _phase(app_update) is None
    with pytest.raises(deploy.UpdateRefused):
        deploy.prepare_update(app_update, "2")


def test_interrupted_rollback_finishes_from_the_saved_pair_on_next_launch(update: Update) -> None:
    app_update, server = update
    deploy.prepare_update(app_update, "2")
    _install(app_update, build="2")
    server.failing_build = "2"
    with patch.object(deploy, "DEFAULT_STARTUP_TIMEOUT", 0), patch.object(deploy, "_copy_app", side_effect=KeyboardInterrupt), \
            pytest.raises(KeyboardInterrupt):
        deploy.reconcile_update(app_update)
    assert _phase(app_update) == "rolling-back"
    assert deploy.reconcile_update(app_update) == "rolled back"
    assert (app_update.app / "Contents/MacOS/Mediaforce").read_bytes() == b"old app" and _phase(app_update) is None


def test_verified_candidate_keeps_launch_item_and_every_earlier_pause(update: Update) -> None:
    app_update, _server = update
    saved = plistlib.loads(app_update.paths.plist.read_bytes())
    deploy.prepare_update(app_update, "2")
    _install(app_update, build="2")
    assert deploy.reconcile_update(app_update) == "updated"
    candidate = plistlib.loads(app_update.paths.plist.read_bytes())
    assert candidate["MediaforceAppCodeHash"] != saved["MediaforceAppCodeHash"]
    assert candidate["MediaforceAppBuild"] == "2"
    unchanged = {"MediaforceAppCodeHash": None, "MediaforceAppBuild": None}
    assert {**candidate, **unchanged} == {**saved, **unchanged}
    assert _work(app_update) == (True, False, False) and _phase(app_update) is None


def test_candidate_answering_as_another_build_is_rolled_back(update: Update) -> None:
    app_update, server = update
    deploy.prepare_update(app_update, "2")
    _install(app_update, build="2")
    server.answering_build = "1"
    assert deploy.reconcile_update(app_update) == "rolled back"
    assert deploy.bundle_build(app_update.app) == "1" and "2" in deploy._failed(app_update)


def test_proof_build_refuses_the_live_support_folder(tmp_path: Path) -> None:
    from mediaforce.ops.runtime_install import RuntimeProtectionError, require_own_support

    proof = _app(tmp_path / "Proof.app", build="1", code=b"", MediaforceServiceLabel="com.mediaforce.web.proof")
    live_database = tmp_path / "Library/Application Support/mediaforce/library.sqlite3"
    with pytest.raises(RuntimeProtectionError):
        require_own_support(proof, live_database, tmp_path)
    require_own_support(proof, tmp_path / "proof/library.sqlite3", tmp_path)


def test_bundle_without_its_info_never_takes_the_live_identity(tmp_path: Path) -> None:
    from mediaforce.ops.runtime_install import bundle_service

    (tmp_path / "Broken.app/Contents").mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        bundle_service(tmp_path / "Broken.app")


@pytest.mark.parametrize("database", ["the live database", "beside the live database", "its own folder"])
def test_proof_build_refuses_the_controller_database_wherever_its_config_puts_it(tmp_path: Path, database: str) -> None:
    from mediaforce.ops.runtime_install import RuntimeProtectionError, require_own_support

    proof = _app(tmp_path / "Proof.app", build="1", code=b"", MediaforceServiceLabel="com.mediaforce.web.proof")
    live_config = tmp_path / "custom/live.toml"
    live_config.parent.mkdir()
    live_config.write_text(f'[state]\ndb_path = "{tmp_path}/custom/library.sqlite3"\nrun_manifest_dir = "{tmp_path}/custom/runs"\n'
                           f'web_state_dir = "{tmp_path}/custom/web"\n[media]\nsource_roots = {{}}\n')
    live = tmp_path / "Library/LaunchAgents/com.mediaforce.web.plist"
    live.parent.mkdir(parents=True)
    live.write_bytes(plistlib.dumps({"ProgramArguments": ["/Applications/Mediaforce.app/Contents/MacOS/mediaforce-server",
                                                          "--config", str(live_config)]}))
    proof_database = {"the live database": tmp_path / "custom/library.sqlite3", "beside the live database": tmp_path / "custom/proof.sqlite3",
                      "its own folder": tmp_path / "proof/library.sqlite3"}[database]
    if database == "its own folder":
        require_own_support(proof, proof_database, tmp_path)
        return
    with pytest.raises(RuntimeProtectionError):
        require_own_support(proof, proof_database, tmp_path)


def test_proof_build_names_the_live_launch_item_it_cannot_read(tmp_path: Path) -> None:
    from mediaforce.ops.runtime_install import RuntimeProtectionError, require_own_support

    proof = _app(tmp_path / "Proof.app", build="1", code=b"", MediaforceServiceLabel="com.mediaforce.web.proof")
    live = tmp_path / "Library/LaunchAgents/com.mediaforce.web.plist"
    live.parent.mkdir(parents=True)
    live.write_bytes(plistlib.dumps({"ProgramArguments": ["/old/clone/.venv/bin/mediaforce-web"], "WorkingDirectory": "/old/clone"}))
    with pytest.raises(RuntimeProtectionError, match="com.mediaforce.web.plist or the config it names cannot be read"):
        require_own_support(proof, tmp_path / "proof/library.sqlite3", tmp_path)


@pytest.mark.parametrize("legacy", [False, True])
def test_rollback_refuses_a_switched_database_before_stopping_service(update: Update, legacy: bool) -> None:
    change, server = update
    deploy.prepare_update(change, "2")
    _install(change, build="2")
    intent = _intent(change)
    if legacy:
        del intent["database"]
    deploy._write_intent(change.support, {**intent, "phase": "starting"})
    change.config_path.write_text(change.config_path.read_text().replace("library.sqlite3", "other.sqlite3"))
    change = deploy.AppUpdate(change.config_path, change.app, change.home)
    with sqlite3.connect(change.config.paths.db_path) as other:
        other.execute("create table other_library (id integer)")
    calls = list(server.launchctl)
    with pytest.raises(deploy.UpdateRefused):
        deploy.rollback_update(change)
    assert server.launchctl == calls
    with sqlite3.connect(change.config.paths.db_path) as other:
        assert other.execute("select * from other_library").fetchall() == []


def test_an_identical_copy_cannot_prepare_the_installed_service(update: Update, tmp_path: Path) -> None:
    change, server = update
    other = tmp_path / "second" / change.app.name
    shutil.copytree(change.app, other)
    with pytest.raises(deploy.UpdateRefused):
        deploy.prepare_update(deploy.AppUpdate(change.config_path, other, change.home), "2")
    assert server.launchctl == [] and _phase(change) is None


def test_rejected_candidate_signature_restores_the_prepared_pair(update: Update) -> None:
    change, _ = update
    deploy.prepare_update(change, "2")
    _install(change, build="2")

    def verify(app: Path) -> None:
        if app == change.app and deploy.bundle_build(app) == "2":
            raise deploy.LoginItemError("invalid candidate")

    with patch.object(deploy, "_verify_signed_bundle", side_effect=verify):
        assert deploy.reconcile_update(change) == "rolled back"
    assert deploy.bundle_build(change.app) == "1" and _phase(change) is None


def test_reopened_candidate_retries_identity_without_starting_twice(update: Update) -> None:
    change, server = update
    deploy.prepare_update(change, "2")
    _install(change, build="2")
    with patch.object(deploy, "wait_until_healthy", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        deploy.reconcile_update(change)
    attempts = 0

    def flaky_identity(base: str, route: str) -> dict[str, Any]:
        nonlocal attempts
        if route == "/api/release/work":
            attempts += 1
            if attempts == 1:
                raise TimeoutError("one lost response")
        return server.api(base, route)

    with patch.object(deploy, "_api", side_effect=flaky_identity), patch.object(deploy, "_listener_is_closed", return_value=False), \
            patch.object(deploy, "start_saved_launch_item", side_effect=RuntimeError("already running")):
        assert deploy.reconcile_update(change) == "updated"
    assert attempts >= 2 and deploy._failed(change) == []


def test_prepare_recovers_after_a_failed_pointer_write(update: Update) -> None:
    change, _ = update
    with patch.object(deploy, "retain_deploy_stage", side_effect=OSError("disk full")), pytest.raises(OSError):
        deploy.prepare_update(change, "2")
    deploy.prepare_update(change, "2")
    assert _phase(change) == "prepared"


def test_download_keeps_its_backup_across_quit_until_sparkle_aborts_or_installs(update: Update) -> None:
    change, server = update
    deploy.prepare_update(change, "2")
    deploy._write_intent(change.support, {**_intent(change), "phase": "downloading"})
    calls = list(server.launchctl)
    with pytest.raises(deploy.UpdateRefused):
        deploy.back_out_update(change)
    assert calls == server.launchctl and _phase(change) == "downloading"
    with pytest.raises(deploy.UpdateRefused):
        deploy.back_out_update(change, aborted_build="2")
    deploy._write_intent(change.support, {**_intent(change), "phase": "prepared"})
    deploy.back_out_update(change, aborted_build="2")
    assert _phase(change) is None
    deploy.prepare_update(change, "2")
    deploy._write_intent(change.support, {**_intent(change), "phase": "downloading"})
    _install(change, build="2")
    assert deploy.reconcile_update(change) == "updated"


@pytest.mark.parametrize("transport_failure", [False, True])
def test_a_candidate_that_repeatedly_fails_the_identity_request_is_quarantined(update: Update, transport_failure: bool) -> None:
    from email.message import Message
    from urllib.error import HTTPError

    change, server = update
    deploy.prepare_update(change, "2")
    _install(change, build="2")

    def broken(base: str, route: str) -> dict[str, Any]:
        if route == "/api/release/work":
            if transport_failure:
                raise ConnectionResetError("candidate disconnected")
            raise HTTPError(base + route, 500, "fixture failure", Message(), None)
        return server.api(base, route)

    with patch.object(deploy, "_api", side_effect=broken):
        assert deploy.reconcile_update(change) == "rolled back"
    assert "2" in deploy._failed(change)


def test_unbound_legacy_preparation_finishes_against_its_unchanged_database(update: Update) -> None:
    change, _ = update
    deploy.prepare_update(change, "2")
    intent = _intent(change)
    del intent["database"]
    stage = Path(intent["stage"])
    (stage / "config.toml").unlink()
    with (stage / "before.sqlite").open("r+b") as saved:
        saved.seek(96)
        saved.write((3_008_002).to_bytes(4, "big"))
    deploy._write_intent(change.support, intent)
    _install(change, build="2")
    assert deploy.reconcile_update(change) == "updated"


def _release_settings(update: deploy.AppUpdate) -> deploy.AppUpdate:
    config = update.support / "runtime/releases/old/config/defaults.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        f'[config]\ninclude_files = ["folder-defaults.toml"]\n[state]\nreview_dir = "{update.support}/review"\n'
        + update.config_path.read_text(encoding="utf-8").split("[state]\n", 1)[1], encoding="utf-8")
    config.with_name("folder-defaults.toml").write_text('[planning]\ndefault_limit = 31\n', encoding="utf-8")
    credentials = config.parents[1] / ".env"
    credentials.write_text("MEDIAFORCE_FIXTURE=example\n", encoding="utf-8")
    credentials.chmod(0o600)
    paths = LoginItemPaths(update.app, update.home, config, credentials)
    paths.plist.write_bytes(render_login_item_plist(paths))
    return deploy.AppUpdate(config, update.app, update.home)


def test_update_and_pre_move_rollback_work_with_release_checkout_removed(update: Update) -> None:
    initial, _ = update
    old = _release_settings(initial)
    deploy.prepare_update(old, "2")
    intent = _intent(old)
    stage = Path(intent["stage"])
    earlier = stage.with_name("before-settings-move")
    shutil.copytree(stage, earlier)
    previous = deploy.SavedService.read(earlier / "launch-item.before.plist")
    _install(old, build="2")
    with patch.object(deploy, "require_storage_admission", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        deploy.reconcile_update(old)
    interrupted = deploy.SavedService.read(old.paths.plist)
    assert deploy.reconcile_update(deploy.AppUpdate(interrupted.config_path, old.app, old.home)) == "updated"
    shutil.rmtree(old.support / "runtime/releases")

    current = deploy.SavedService.read(old.paths.plist)
    assert current.config_path.is_relative_to(old.support)
    assert deploy.load_config(current.config_path).planning["default_limit"] == 31
    assert current.credentials_path is not None and current.credentials_path.is_relative_to(old.support)
    assert current.credentials_path.stat().st_mode & 0o777 == 0o600
    assert current.credentials_path.read_text(encoding="utf-8") == "MEDIAFORCE_FIXTURE=example\n"
    moved = deploy.AppUpdate(current.config_path, old.app, old.home)
    deploy.prepare_update(moved, "3")
    later = Path(_intent(moved)["stage"])
    assert deploy.SavedService.read(later / "launch-item.before.plist").config_path == current.config_path
    deploy.back_out_update(moved)

    deploy._write_intent(moved.support, {**intent, "stage": str(earlier), "phase": "failed"})
    deploy.rollback_update(moved)
    restored = deploy.SavedService.read(old.paths.plist)
    assert deploy.bundle_build(old.app) == previous.build
    assert restored.config_path == current.config_path and restored.credentials_path == current.credentials_path
    assert deploy.load_config(restored.config_path).paths.db_path == old.config.paths.db_path
    assert _work(moved) == (True, False, False)


@pytest.mark.parametrize("problem", ["relative state", "public credentials", "different destination"])
def test_conflicting_settings_keep_their_paths_without_excluding_the_build(update: Update, problem: str) -> None:
    initial, _ = update
    old = _release_settings(initial)
    saved = deploy.SavedService.read(old.paths.plist)
    credentials = old.config_path.parents[1] / ".env"
    previous_copy = None
    if problem == "relative state":
        content = old.config_path.read_text(encoding="utf-8")
        old.config_path.write_text(content.replace(str(old.support / "runs"), "my-runs"), encoding="utf-8")
    elif problem == "public credentials":
        credentials.chmod(0o644)
    else:
        moved = move_release_settings(old.support, plistlib.loads(saved.payload))
        previous_copy = Path(moved[str(credentials)])
        credentials.write_text("MEDIAFORCE_FIXTURE=rotated", encoding="utf-8")
    deploy.prepare_update(old, "2")
    _install(old, build="2")
    assert deploy.reconcile_update(old) == "updated"
    installed = deploy.SavedService.read(old.paths.plist)
    assert installed.config_path == saved.config_path and installed.credentials_path == saved.credentials_path
    if previous_copy is not None:
        assert previous_copy.read_text(encoding="utf-8") != credentials.read_text(encoding="utf-8")
    assert installed.build == "2" and _phase(old) is None


def test_damaged_older_rollback_does_not_disqualify_a_healthy_candidate(update: Update) -> None:
    initial, _ = update
    old = _release_settings(initial)
    deploy.prepare_update(old, "2")
    stage = Path(_intent(old)["stage"])
    unreadable = stage.with_name("damaged-stage") / "launch-item.before.plist"
    unreadable.parent.mkdir()
    unreadable.write_bytes(b"damaged plist")
    _install(old, build="2")
    assert deploy.reconcile_update(old) == "updated"
    current = deploy.SavedService.read(old.paths.plist)
    assert current.config_path != old.config_path
    assert deploy.SavedService.read(stage / "launch-item.before.plist").config_path == current.config_path
    assert unreadable.read_bytes() == b"damaged plist"
