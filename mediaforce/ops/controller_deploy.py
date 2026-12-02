"""Staged installation of a release on the controller, and the app's own update. Invoke only in an authorized release window."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import filecmp
import json
import logging
import os
from functools import cached_property
from http.client import HTTPException
import plistlib
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.request import urlopen

from mediaforce.core.config import MediaforceConfig, load_config
from mediaforce.core.db import open_readonly_db
from mediaforce.core.db_migrations import SQLITE_BUSY_TIMEOUT_MS
from mediaforce.core.utils import timestamp
from mediaforce.encoding.delivery_lock import archive_activity, delivery_lock
from mediaforce.encoding.encode_queue import DEFAULT_QUEUE_NAME
from mediaforce.ops.login_item import (
    CommandRunner, LoginItemError, LoginItemPaths, _atomic_write, _bootstrap, _bundle_code_hash, _launch_domain, _launch_target,
    _require_success, _run_command, _verify_signed_bundle, disable_login_item, render_login_item_plist, unload_login_item,
)
from mediaforce.ops.runtime_install import (
    SERVICE_LABEL, UNKNOWN_FINISH_ALLOWANCE_SECONDS, UPDATE_INTENT_NAME, bundle_build, bundle_service, read_update_intent, register_runtime_roots,
    require_own_support, require_private_credentials, retain_deploy_stage, retained_deploy_stage, runtime_activity, saved_file_arguments, saved_service_config,
)
from mediaforce.ops.service_settings import migrate_launch_item, relocate_rollback_items
from mediaforce.web.runtime.controller_storage_recovery import READY_FRESHNESS_SECONDS
from mediaforce.web.runtime.release_work import release_work_payload
from mediaforce.web.runtime_lock import exclusive_mediaforce_runtime_lock, reserve_mediaforce_database_identity


_logger = logging.getLogger(__name__)

DEFAULT_STARTUP_TIMEOUT = 180
DEPLOY_LOCK_WAIT_SECONDS = 600
MAC_APP_NAME = "Mediaforce.app"
APPLICATIONS_APP = Path("/Applications") / MAC_APP_NAME
STORAGE_CHECK_SECONDS = 60
UPDATE_FAILED_NAME = "failed-update-builds.json"
# The update record's phase while a release is installed over the saved service: it holds new work, publication and
# cleanup until the new server passed its checks, and lets only the release's own server start.
INSTALLING = "installing"


def _api(base_url: str, route: str) -> dict:
    with urlopen(base_url + route, timeout=10) as response:
        return json.load(response)


def require_paused_idle_dashboard(dashboard: dict) -> None:
    queue, calibration = dashboard["encode_queue"], dashboard["calibration_queue"]
    if queue["state"]["is_paused"] is not True or any(
        value != 0 for value in (queue["running_count"], calibration["sample"]["running_count"], calibration["full"]["running_count"])
    ):
        raise RuntimeError("work is running or the encode queue is not paused; not deploying")


def require_storage_admission(base_url: str, started_at: datetime) -> None:
    """A record written once at startup reads fresh for a whole freshness window, so the candidate passes only when
    its storage check is still running a full window after its first pass and still lets work start or names a
    real reason (#1340)."""
    first_pass = _storage_pass_since(base_url, started_at, checked=False, wait_seconds=STORAGE_CHECK_SECONDS)
    _storage_pass_since(
        base_url, first_pass + timedelta(seconds=READY_FRESHNESS_SECONDS), checked=True,
        wait_seconds=READY_FRESHNESS_SECONDS + STORAGE_CHECK_SECONDS,
    )


def _storage_pass_since(base_url: str, since: datetime, *, checked: bool, wait_seconds: int) -> datetime:
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            hosts = _api(base_url, "/api/hosts")
            admission = hosts["controller_storage_admission"]
            updated_at = hosts["controller_storage"]["updated_at"]
            passed_at = datetime.fromisoformat(updated_at) if updated_at else None
            if passed_at is not None and passed_at >= since and (admission["checked"] is True or not checked):
                return passed_at
            issue = admission["issue"] or "its storage check has not run again"
        except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
            issue = f"storage could not be read ({exc})"
        if time.monotonic() >= deadline:
            raise RuntimeError(f"candidate storage check is not keeping work admissible: {issue}")
        time.sleep(5)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def backup_database(database: Path, destination: Path, *, pause_queue: bool = False) -> None:
    if destination.exists():
        raise RuntimeError("backup already exists; use a fresh deploy stage")
    with sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True) as source:
        with sqlite3.connect(destination) as backup:
            source.backup(backup)
            if pause_queue:
                backup.execute(
                    "INSERT INTO encode_queue_state (queue_name, is_paused, stop_requested, active_job_id, updated_at) "
                    "VALUES (?, 1, 0, NULL, ?) ON CONFLICT (queue_name) DO UPDATE SET "
                    "is_paused = 1, updated_at = excluded.updated_at",
                    (DEFAULT_QUEUE_NAME, timestamp()),
                )
                backup.commit()
            if backup.execute("pragma quick_check").fetchall() != [("ok",)]:
                raise RuntimeError("database backup failed quick_check")


def require_stopped_idle_controller(config: MediaforceConfig, *, port: int = 8777) -> None:
    require_closed_listener(port)
    with open_readonly_db(config.paths.db_path) as connection:
        counts = [
            connection.exec_driver_sql(statement).scalar_one()
            for statement in (
                "SELECT COUNT(*) FROM encode_jobs WHERE status = 'running'",
                "SELECT COUNT(*) FROM calibration_jobs WHERE status IN ('starting', 'running')",
                "SELECT COUNT(*) FROM scan_runs WHERE status = 'running'",
                "SELECT COUNT(*) FROM library_item_evidence_state WHERE work_status = 'running'",
            )
        ]
    if any(counts):
        raise RuntimeError("stopped controller still records running work; reconcile that work before deploying")


def require_closed_listener(port: int = 8777) -> None:
    if not _listener_is_closed(port):
        raise RuntimeError(f"port {port} is still listening")


class ListenerStillOpen(RuntimeError):
    pass


def wait_for_closed_listener(port: int) -> None:
    for _ in range(15):
        if _listener_is_closed(port):
            return
        time.sleep(1)
    raise ListenerStillOpen(f"port {port} still listening")


def wait_until_healthy(base_url: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            _api(base_url, "/api/dashboard/scan-job")
            return
        except (OSError, HTTPException, ValueError) as exc:
            if time.monotonic() >= deadline:
                raise RuntimeError("candidate did not become healthy") from exc
            time.sleep(1)


def start_saved_launch_item(plist: Path, runner: CommandRunner | None = None, *, recovering: bool = False) -> None:
    """Start exactly the saved launch item, never one regenerated by new code."""
    runner = runner or _run_command
    target = _launch_target(plist.stem)
    _require_success(runner(["/bin/launchctl", "enable", target]), "enable the saved login item")
    if recovering and runner(["/bin/launchctl", "print", target]).returncode == 0:
        _require_success(runner(["/bin/launchctl", "kickstart", target]), "start the registered login item")
        return
    _bootstrap(runner, _launch_domain(), plist)


def _listener_is_closed(port: int = 8777) -> bool:
    probe = subprocess.run(["/usr/sbin/lsof", f"-tiTCP:{port}", "-sTCP:LISTEN"], capture_output=True, check=False)
    if probe.returncode == 1 and not probe.stdout and not probe.stderr:
        return True
    if probe.returncode != 0:
        raise RuntimeError("cannot verify listener state")
    return False


# A verified release replaces whatever the saved service runs: the clone-based runtime on its first install, or a
# bundled app that cannot update itself. One staged transaction: paused and idle, the port closed, a checked backup,
# the app installed, its server started through the same launch item and checked before work resumes. Old code
# starts again only while the database is provably untouched.


@dataclass(frozen=True, slots=True)
class SavedService:
    payload: bytes
    config_path: Path
    credentials_path: Path | None
    legacy_root: Path | None
    build: str | None

    @classmethod
    def read(cls, plist: Path) -> SavedService:
        payload = plist.read_bytes()
        item = plistlib.loads(payload)
        arguments = item["ProgramArguments"]
        bundled = Path(arguments[0]).name == "mediaforce-server"
        legacy_root = None if bundled else Path(item["WorkingDirectory"])
        config = saved_service_config(item)
        index = saved_file_arguments(item).get("--credentials")
        credentials = Path(arguments[index]) if index is not None else None
        if credentials is None and legacy_root is not None and (legacy_root / ".env").is_file():
            credentials = legacy_root / ".env"
        if config is None or not config.is_absolute():
            raise RuntimeError(f"the saved service at {plist} names no absolute config")
        return cls(payload, config, credentials, legacy_root, item.get("MediaforceAppBuild"))

    @property
    def bundled(self) -> bool:
        return self.legacy_root is None

    @property
    def protected_roots(self) -> tuple[Path, ...]:
        """The clone runtime, and the exact config and credential files the service reads."""
        return tuple(path for path in (self.legacy_root, self.config_path, self.credentials_path) if path is not None)


@dataclass(frozen=True, slots=True)
class ReleaseInstall:
    app: Path
    install: Path
    stage: Path
    home: Path
    saved: SavedService
    config: MediaforceConfig
    stopped: bool
    startup_timeout: int

    @property
    def port(self) -> int:
        return bundle_service(self.app)[1]

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def previous(self) -> LoginItemPaths:
        return LoginItemPaths(self.app, self.home)

    @property
    def service(self) -> LoginItemPaths:
        return LoginItemPaths(self.install, self.home, self.saved.config_path, self.saved.credentials_path,
                              saved_label=self.previous.label)

    @property
    def support(self) -> Path:
        return self.config.paths.db_path.parent

    @property
    def credentials(self) -> Path | None:
        implicit = self.support / ".env"
        return self.saved.credentials_path or (implicit if self.saved.bundled and implicit.exists() else None)


def install_release(
    app: Path, stage: Path, home: Path, *, evidence: dict[str, str], install: Path = APPLICATIONS_APP,
    startup_timeout: int = DEFAULT_STARTUP_TIMEOUT, stopped: bool = False, allow_unknown_build: bool = False,
) -> None:
    if (bundle_service(app)[0] == SERVICE_LABEL) != (install.resolve() == APPLICATIONS_APP.resolve()):
        raise RuntimeError(f"only the live app installs at {APPLICATIONS_APP}, and it installs nowhere else")
    plist = LoginItemPaths(app, home).plist
    support = load_config(SavedService.read(plist).config_path).paths.db_path.parent
    # The release flow's own pause request can start the hourly cleanup, so installing waits for it. Everything this
    # decides on is read again once it holds the lock: another installation or update may have finished meanwhile.
    with runtime_activity(support, wait_seconds=DEPLOY_LOCK_WAIT_SECONDS) as acquired:
        if not acquired:
            raise RuntimeError(f"cleanup or another deploy stayed active for {DEPLOY_LOCK_WAIT_SECONDS // 60} minutes; retry after it finishes")
        saved = SavedService.read(plist)
        config = load_config(saved.config_path)
        if config.paths.db_path.parent != support:
            raise RuntimeError("the saved service changed to another database while this install waited; run it again")
        if saved.build is None and not stopped:
            saved = replace(saved, build=_running_build(app))
        _require_installable(app, install, saved, config, home, stopped=stopped, allow_unknown_build=allow_unknown_build)
        _switch(ReleaseInstall(app, install, stage, home, saved, config, stopped, startup_timeout), {
            **evidence, "previous_build": saved.build or ("unknown" if saved.bundled else "clone runtime")})


SHOW_UPDATE_NOTICE = """function showUpdateNotice(message) {
  ObjC.import('CoreFoundation');
  const status = $.CFUserNotificationDisplayNotice(0, $.kCFUserNotificationNoteAlertLevel, null, null, null,
      $('Mediaforce updates need attention'), $(message), null);
  if (status !== 0) throw Error('Could not show the update notice (' + status + ')');
}
"""
RUNNING_APPS_SCRIPT = SHOW_UPDATE_NOTICE + """ObjC.import('AppKit');
function runningApps() {
  const apps = $.NSWorkspace.sharedWorkspace.runningApplications, rows = [];
  for (let i = 0; i < apps.count; i++) {
    const app = apps.objectAtIndex(i);
    if (!app.bundleURL.isNil()) rows.push([app.processIdentifier, app.bundleURL.URLByResolvingSymlinksInPath.path.js]);
  }
  return rows;
}
function recoveryPhase(record) {
  const text = $.NSString.stringWithContentsOfFileEncodingError(record, $.NSUTF8StringEncoding, null);
  try { return JSON.parse(ObjC.unwrap(text))?.phase; } catch { return null; }
}
function openForUpdate(url) {
  const options = $.NSWorkspaceLaunchWithoutActivation | $.NSWorkspaceLaunchAndHide;
  $.NSWorkspace.sharedWorkspace.launchApplicationAtURLOptionsConfigurationError(url, options, $({}), null);
}
function recover(path, record) {
  const url = $.NSURL.fileURLWithPath(path).URLByResolvingSymlinksInPath;
  let missing = false, notified = false;
  while ($.NSFileManager.defaultManager.fileExistsAtPath(record)) {
    const phase = recoveryPhase(record);
    if (phase === 'installing' || runningApps().some(row => row[1] === url.path.js)) {
      missing = notified = false;
    } else {
      if (['saving', 'prepared', 'starting', 'restoring', 'failed'].includes(phase)) {
        openForUpdate(url);
      }
      if (missing && !notified) {
        showUpdateNotice('Open Mediaforce to finish its update. Your work is on hold.');
        notified = true;
      }
      missing = true;
    }
    delay(60);
  }
}
function run(argv) {
  if (argv[0] === 'recover') return recover(argv[1], argv[2]);
  if (argv[0] === 'quit') { $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(argv[1])).terminate; return ''; }
  return runningApps().map(row => row.join('\\t')).join('\\n');
}"""
APP_QUIT_SECONDS = 30


def relaunch_installed_app(install: Path, runner: CommandRunner | None = None) -> str:
    """After a release replaced the app, a copy still running from that path quits and opens again from the new
    bundle, as Sparkle does after an update. It is found by its bundle path, so a proof install only ever restarts the
    proof's own app. One that does not quit in APP_QUIT_SECONDS is left running and needs a manual restart."""
    run = runner or _run_command
    pids = _apps_running_from(install, run)
    if not pids:
        return "not running"
    for pid in pids:
        run(["/usr/bin/osascript", "-l", "JavaScript", "-e", RUNNING_APPS_SCRIPT, "quit", str(pid)])
    for _ in range(APP_QUIT_SECONDS):
        running = _apps_running_from(install, run)
        if not running:
            _require_success(run(["/usr/bin/open", str(install)]), "open the installed app again")
            return "relaunched"
        if set(pids).isdisjoint(running):
            return "relaunched"
        time.sleep(1)
    return "needs a manual restart"


def _apps_running_from(install: Path, run: CommandRunner) -> list[int]:
    listed = run(["/usr/bin/osascript", "-l", "JavaScript", "-e", RUNNING_APPS_SCRIPT, "list"])
    _require_success(listed, "list running apps")
    rows = (line.split("\t", 1) for line in listed.stdout.splitlines() if "\t" in line)
    return [int(pid) for pid, path in rows if Path(path).resolve() == install.resolve()]


UPDATE_APP_NOTICE = SHOW_UPDATE_NOTICE + "showUpdateNotice('Open Mediaforce and choose Check for Updates.');"


def _run_update_app_command(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, encoding="utf-8", timeout=15, check=False)


@dataclass(slots=True)
class UpdateAppWatch:
    app: Path
    support: Path
    live: bool
    reopening: bool = False
    notified: bool = False

    @classmethod
    def for_service(cls, support: Path) -> UpdateAppWatch | None:
        from mediaforce.ops.runtime_install import bundled_app_path

        app = bundled_app_path()
        if app is None:
            return None
        label, _ = bundle_service(app)
        if os.environ.get("XPC_SERVICE_NAME") != label:
            return None
        if not plistlib.loads((app / "Contents/Info.plist").read_bytes()).get("SUFeedURL"):
            return None
        return cls(app, support, live=label == SERVICE_LABEL)

    def check(self) -> None:
        if (read_update_intent(self.support) or {}).get("phase") == INSTALLING:
            return
        previously_missing = self.reopening
        self.reopening = True
        try:
            if _apps_running_from(self.app, _run_update_app_command):
                self.reopening = self.notified = False
            else:
                _require_success(_run_update_app_command(["/usr/bin/open", "-g", "-j", str(self.app)]), "open Mediaforce for updates")
        finally:
            if previously_missing and self.reopening and self.live and not self.notified:
                _require_success(_run_update_app_command(["/usr/bin/osascript", "-l", "JavaScript", "-e", UPDATE_APP_NOTICE]),
                                 "show the update warning")
                self.notified = True


def _running_build(app: Path) -> str | None:
    return (_api(f"http://127.0.0.1:{bundle_service(app)[1]}", "/api/release/work").get("server") or {}).get("build")


def _require_installable(app: Path, install: Path, saved: SavedService, config: MediaforceConfig, home: Path, *, stopped: bool,
                         allow_unknown_build: bool) -> None:
    require_own_support(app, config.paths.db_path, home)
    unfinished = read_update_intent(config.paths.db_path.parent) or {}
    # A stranded installation continues as a stopped one of the same or a newer release; anything else is reconciled
    # through the app's update steps first.
    phase = unfinished.get("phase")
    can_continue = phase in {INSTALLING, "rolling-back"} or (
        phase in {"prepared", "downloading", "starting", "failed"} and unfinished.get("app") == str(install)
        and bundle_build(install) == unfinished.get("to")
    )
    continuing = stopped and can_continue and int(bundle_build(app) or 0) >= int(unfinished.get("to") or 0)
    if continuing and unfinished.get("database") is not None:
        _require_saved_database(config, unfinished)
    if unfinished and not continuing:
        raise RuntimeError("an app update or install is unfinished; continue it with --stopped and the same or a newer "
                           "release, or roll it back with the installed app's `service update rollback`")
    if saved.bundled and saved.build is None and not allow_unknown_build:
        raise RuntimeError("the saved service does not record which build last ran on this database; "
                           "pass --allow-unknown-build only after confirming the release is not older")
    if saved.build is not None and int(saved.build) > int(bundle_build(app) or 0):
        raise RuntimeError(f"build {saved.build} is installed; an older release never runs on its database")


def _switch(job: ReleaseInstall, evidence: dict[str, str]) -> None:
    _require_fresh_stage(job.stage, job.support)
    if (credentials := job.credentials) is not None:
        require_private_credentials(credentials)
    if not job.stopped:
        _require_running_server(job)
    job.stage.mkdir(parents=True)
    _atomic_write(job.stage / "launch-item.before.plist", job.saved.payload)
    _atomic_write(job.stage / "release.json", json.dumps(evidence, indent=2).encode())
    if _is_present(job.install):
        _copy_app(job.install, job.stage / MAC_APP_NAME)
    register_runtime_roots(job.support, *job.saved.protected_roots, *([job.credentials] if job.credentials else []))
    if not job.stopped:
        _require_running_server(job)
    candidate_started = app_replaced = False
    try:
        disable_login_item(job.previous)
        wait_for_closed_listener(job.port)
        intent, pending_encode = _back_up_stopped_database(job)
        install_app(job.app, job.install)
        app_replaced = True
        _verify_signed_bundle(job.install)
        _atomic_write(job.service.plist, render_login_item_plist(job.service))
        candidate_started = True
        if intent["resume_encode"]:
            _resume_installed_encode_queue(job.config)
        started_at = _utc_now()
        start_saved_launch_item(job.service.plist)
        wait_until_healthy(job.base_url, job.startup_timeout)
        _require_server(job.base_url, bundle_build(job.install), job.config, pending_encode)
        require_storage_admission(job.base_url, started_at)
    except Exception as failure:
        if candidate_started:
            _record_failed_build(job.support, bundle_build(job.app))
        if candidate_started or job.stopped or isinstance(failure, ListenerStillOpen):
            # Migrations, an unknown process on the port or a database the stopped install already touched require
            # reconciliation; old code never starts on them, and the record keeps work held until then.
            _hold_for_reconciliation(job, failure)
        else:
            _restore_previous(job, failure, app_replaced=app_replaced)
        raise
    stage = Path(intent["stage"])
    if intent.get("database") is not None and _stage_can_restore(stage):
        retain_deploy_stage(job.support, stage)
    elif not _stage_can_restore(retained_deploy_stage(job.support)):
        repaired = Path(tempfile.mkdtemp(prefix="repaired-", dir=job.stage.parent))
        _atomic_write(repaired / "launch-item.before.plist", job.service.plist.read_bytes())
        _copy_app(job.install, repaired / MAC_APP_NAME)
        if not usable_saved_app(repaired):
            raise UpdateRefused("The repaired app could not be saved. Work stays held until repair completes.")
        backup_database(job.config.paths.db_path, repaired / "before.sqlite", pause_queue=True)
        retain_deploy_stage(job.support, repaired)
    _end_intent(job.support, job.service)


def _resume_installed_encode_queue(config: MediaforceConfig) -> None:
    with exclusive_mediaforce_runtime_lock(config, owner_payload={"operation": "release-install"}):
        reserve_mediaforce_database_identity(config)
        with closing(sqlite3.connect(config.paths.db_path.resolve().as_uri() + "?mode=rw", uri=True)) as database, database:
            database.execute("UPDATE encode_queue_state SET is_paused = 0, stop_requested = 0, updated_at = ? "
                             "WHERE queue_name = ?", (timestamp(), DEFAULT_QUEUE_NAME))


def _hold_for_reconciliation(job: ReleaseInstall, failure: Exception) -> None:
    try:
        disable_login_item(job.previous)
    except Exception as cleanup:
        failure.add_note(f"stopping the service also failed; stop it with launchctl bootout: {cleanup}")
    if (intent := read_update_intent(job.support)) is not None:
        _write_intent(job.support, {**intent, "failure": str(failure)})


def _require_fresh_stage(stage: Path, support: Path) -> None:
    if stage.absolute() != stage.resolve() or stage.parent != support / "deployments":
        raise RuntimeError(f"deploy stage must be a real directory directly under {support / 'deployments'}")
    if stage.exists():
        raise RuntimeError("deploy stage already exists; use a fresh stage")


def _require_running_server(job: ReleaseInstall) -> None:
    work = _observe_work(job.base_url, job.config.paths.db_path)
    require_paused_idle_dashboard(work.dashboard)
    if work.running:
        raise RuntimeError(f"work is still running: {', '.join(work.running)}")
    database = str(job.config.paths.db_path.resolve())
    running = (work.release.get("server") or {}).get("database")
    if running != database:
        raise RuntimeError(f"the running server uses {running}, not the saved config's database {database}")


def _back_up_stopped_database(job: ReleaseInstall) -> tuple[dict[str, Any], int]:
    config = job.config
    with exclusive_mediaforce_runtime_lock(config, owner_payload={"operation": "release-install"}):
        reserve_mediaforce_database_identity(config)
        require_stopped_idle_controller(config, port=job.port)
        if _publishing(config.paths.db_path):
            raise RuntimeError("a file is still being published; reconcile it before installing")
        backup_database(config.paths.db_path, job.stage / "before.sqlite", pause_queue=job.stopped)
        original = read_update_intent(job.support) or {}
        intent = {
            "phase": INSTALLING, "from": original.get("from", job.saved.build), "to": bundle_build(job.app),
            "stage": original.get("stage", str(job.stage)), "app": str(job.install),
            "database": original.get("database") if original.get("stage") else str(config.paths.db_path.resolve()),
            "resume_encode": original.get("resume_encode", not job.stopped),
        }
        _write_intent(job.support, intent)
        pending_encode = release_work_payload(config.paths.db_path)["counts"]["pending_encode"]
    return intent, pending_encode


def _require_saved_database(config: MediaforceConfig, intent: dict) -> None:
    recorded = intent.get("database")
    database = config.paths.db_path.resolve()
    if recorded is None and intent.get("stage") and database.is_file():
        stage = Path(intent["stage"])
        with tempfile.TemporaryDirectory(dir=stage) as scratch:
            current = Path(scratch) / "database.sqlite"
            backup_database(database, current)
            saved = stage / "before.sqlite"
            # https://sqlite.org/fileformat2.html#write_library_version_number_and_version_valid_for_number
            writer_version_offset = 96
            with saved.open("rb") as original, current.open("r+b") as comparison:
                original.seek(writer_version_offset)
                comparison.seek(writer_version_offset)
                comparison.write(original.read(4))
            if filecmp.cmp(current, saved, shallow=False):
                intent["database"] = str(database)
                _write_intent(database.parent, intent)
                return
    if recorded != str(database):
        raise UpdateRefused("The rollback database cannot be matched to this config. Restore the matching config "
                            "or use the stopped repair to install forward.")


def _require_server(base_url: str, build: str | None, config: MediaforceConfig, pending_encode: int) -> None:
    for attempt in range(3):
        try:
            work = _api(base_url, "/api/release/work")
            break
        except (OSError, HTTPException, ValueError):
            if attempt == 2:
                raise
            time.sleep(1)
    expected = {"build": build, "database": str(config.paths.db_path.resolve())}
    if work.get("server") != expected or work["counts"]["pending_encode"] != pending_encode:
        raise UpdateRefused(f"the started server is not build {build} with the same queued work: {work}")


def _restore_previous(job: ReleaseInstall, failure: Exception, *, app_replaced: bool) -> None:
    # The release never started, so the database is untouched. The record's restoring phase admits the previous build.
    try:
        if app_replaced:
            _restore_previous_app(job)
    except Exception as cleanup:
        failure.add_note(f"restoring the previous app failed, so its service stays disabled with work held: {cleanup}")
        _hold_for_reconciliation(job, failure)
        return
    intent = read_update_intent(job.support)
    if intent is None and _previous_still_serving(job):
        return
    try:
        if intent is not None:
            _write_intent(job.support, {**intent, "phase": "restoring"})
        _atomic_write(job.previous.plist, job.saved.payload)
        start_saved_launch_item(job.previous.plist)
        wait_until_healthy(job.base_url, job.startup_timeout)
    except Exception as cleanup:
        failure.add_note(f"restarting the previous service also failed; work stays held: {cleanup}")
        _hold_for_reconciliation(job, failure)
        return
    if intent is not None:
        _end_intent(job.support, job.service)


def _previous_still_serving(job: ReleaseInstall) -> bool:
    try:
        server = _api(job.base_url, "/api/release/work").get("server") or {}
    except (OSError, HTTPException, ValueError):
        return False
    return server.get("database") == str(job.config.paths.db_path.resolve())


def _record_failed_build(support: Path, build: str | None) -> None:
    failed = support / "runtime" / UPDATE_FAILED_NAME
    try:
        builds = json.loads(failed.read_text())
    except FileNotFoundError:
        builds = []
    _atomic_write(failed, json.dumps([*builds, build]).encode())


def _restore_previous_app(job: ReleaseInstall) -> None:
    saved_app = job.stage / MAC_APP_NAME
    if saved_app.exists():
        install_app(saved_app, job.install)
    else:
        shutil.rmtree(job.install, ignore_errors=True)


def install_app(app: Path, destination: Path) -> None:
    incoming = destination.with_name(f".{destination.name}.incoming")
    replaced = destination.with_name(f".{destination.name}.replaced")
    _restore_interrupted_replacement(destination, replaced)
    shutil.rmtree(incoming, ignore_errors=True)
    _copy_app(app, incoming)
    if _is_present(destination):
        shutil.rmtree(replaced, ignore_errors=True)
        destination.rename(replaced)
    try:
        incoming.rename(destination)
    except OSError:
        _restore_interrupted_replacement(destination, replaced)
        raise
    shutil.rmtree(replaced, ignore_errors=True)


def _restore_interrupted_replacement(installed: Path, replaced: Path) -> None:
    if not _is_present(installed) and _is_present(replaced):
        replaced.rename(installed)


def _is_present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


class UpdateRefused(RuntimeError):
    pass


@dataclass(frozen=True)
class AppUpdate:
    config_path: Path
    app: Path
    home: Path

    @cached_property
    def config(self) -> MediaforceConfig:
        return load_config(self.config_path)

    @property
    def support(self) -> Path:
        return self.config.paths.db_path.parent

    @property
    def port(self) -> int:
        return bundle_service(self.app)[1]

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def paths(self) -> LoginItemPaths:
        return LoginItemPaths(self.app, self.home)

    def file(self, name: str) -> Path:
        return self.support / "runtime" / name


def run_update_step(step: str, app: Path, build: str | None) -> int:
    """The app runs one step and reads one JSON line back. The config is the one its saved service runs with."""
    item = plistlib.loads(LoginItemPaths(app, Path.home()).plist.read_bytes())
    arguments = item["ProgramArguments"]
    config_index = saved_file_arguments(item).get("--config")
    if config_index is None or config_index >= len(arguments):
        print(json.dumps({"error": "The saved service has no config path.", "failed_builds": []}))
        return 1
    update = AppUpdate(Path(arguments[config_index]), app, Path.home())
    error = outcome = None
    try:
        require_own_support(app, update.config.paths.db_path, update.home)
        with runtime_activity(update.support, wait_seconds=DEPLOY_LOCK_WAIT_SECONDS) as acquired:
            if not acquired:
                raise UpdateRefused("cleanup or another update stayed active; try again after it finishes")
            if Path(arguments[0]).name == "mediaforce-server" and Path(arguments[0]) != update.paths.program:
                raise UpdateRefused("Open the installed copy of Mediaforce to manage its update.")
            if step == "prepare":
                prepare_update(update, build or "")
            elif step == "cancel":
                back_out_update(update, aborted_build=build)
            elif step == "rollback":
                outcome = rollback_update(update)
            else:
                outcome = reconcile_update(update)
    except Exception as exc:
        error = str(exc) or type(exc).__name__
    print(json.dumps({"error": error, "outcome": outcome, "intent": read_update_intent(update.support),
                      "failed_builds": _failed(update), "runtime": str(update.file(UPDATE_INTENT_NAME).parent)}))
    return 1 if error else 0


def _recovery_plist(paths: LoginItemPaths) -> Path:
    return paths.plist.with_suffix(".update-recovery.plist")


def _arm_update_recovery(update: AppUpdate) -> None:
    plist = _recovery_plist(update.paths)
    if plist.exists():
        unload_login_item(plist.stem, _run_command)
    _atomic_write(plist, plistlib.dumps({
        "Label": plist.stem, "StartInterval": 60, "RunAtLoad": True,
        "ProgramArguments": ["/usr/bin/osascript", "-l", "JavaScript", "-e", RUNNING_APPS_SCRIPT,
                             "recover", str(update.app.resolve()), str(update.file(UPDATE_INTENT_NAME))],
    }))
    start_saved_launch_item(plist)


def prepare_update(update: AppUpdate, build: str) -> None:
    saved = update.paths.plist.read_bytes()
    if Path(plistlib.loads(saved)["ProgramArguments"][0]) != update.paths.program:
        raise UpdateRefused("Open the app that runs the installed service before updating.")
    if build in _failed(update):
        raise UpdateRefused(f"build {build} failed before; it is not offered again")
    existing = read_update_intent(update.support)
    if existing and (existing.get("database") or existing.get("stage")):
        _require_saved_database(update.config, existing)
    if existing and existing["phase"] in {"saving", "restoring"}:
        back_out_update(update)
        existing = None
    if existing is not None and (existing["phase"] not in {"draining", "prepared"} or bundle_build(update.app) != existing["from"]):
        raise UpdateRefused(f"the update to build {existing.get('to')} is {existing['phase']}; finish or roll it back first")
    # A newer build reuses the same transaction: the saved old pair and the stopped server are just as right for it.
    intent: dict[str, Any] = {**(existing or {"from": bundle_build(update.app), "app": str(update.app)}), "database": str(update.config.paths.db_path.resolve()), "to": build}
    if intent.get("phase") == "prepared":
        _write_intent(update.support, intent)
        return
    database_path = update.config.paths.db_path
    work = _observe_work(update.base_url, database_path)
    uri = database_path.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000)) as database, database:
        database.execute("BEGIN IMMEDIATE")
        running_encodes = [row[0] for row in database.execute("SELECT job_id FROM encode_jobs WHERE status = 'running'")]
        sample_finishes = _sample_finish_estimates(database, work.dashboard["calibration_queue"], _utc_now())
        draining = bool(running_encodes or sample_finishes or work.running)
        if draining:
            intent.setdefault("original_encodes", running_encodes)
            intent["sample_finishes"] = sample_finishes
        else:
            intent.pop("original_encodes", None)
            intent.pop("sample_finishes", None)
        _write_intent(update.support, {**intent, "phase": "draining", "waiting": work.other_work})
    if draining:
        return
    pending_encode = None
    try:
        work = _observe_work(update.base_url, database_path)
        if work.running:
            return
        pending_encode = work.release["counts"]["pending_encode"]
    finally:
        if pending_encode is None and existing is None:
            back_out_update(update)
    stage = update.support / "deployments" / f"update-{intent['from']}-to-{build}-{_utc_now():%Y%m%dT%H%M%S%fZ}"
    try:
        _arm_update_recovery(update)
        stage.mkdir(parents=True)
        _atomic_write(stage / "launch-item.before.plist", saved)
        intent.update(phase="saving", stage=str(stage), pending_encode=pending_encode, waiting=[])
        _write_intent(update.support, intent)
        shutil.copy2(update.config_path, stage / "config.toml")
        _copy_app(update.app, stage / MAC_APP_NAME)
        if not usable_saved_app(stage):
            raise UpdateRefused("the running app does not match its saved service; reconcile before updating")
        disable_login_item(update.paths)
        wait_for_closed_listener(update.port)
        config = update.config
        with exclusive_mediaforce_runtime_lock(config, owner_payload={"operation": "update-prepare"}):
            reserve_mediaforce_database_identity(config)
            require_stopped_idle_controller(config, port=update.port)
            _require_saved_database(config, intent)
            backup_database(config.paths.db_path, stage / "before.sqlite")
        retain_deploy_stage(update.support, stage)
        intent["phase"] = "prepared"
        _write_intent(update.support, intent)
    except Exception as cause:
        try:
            back_out_update(update)
        except Exception as cleanup:
            cause.add_note(f"restarting the old service also failed: {cleanup}")
        raise


def reconcile_update(update: AppUpdate) -> str | None:
    """What each app launch runs: finish the installed candidate, roll back one that fails its checks, or finish
    whatever an interruption left. Returns "updated" or "rolled back" when it did either."""
    intent = read_update_intent(update.support)
    if intent is None:
        _remove_update_recovery(update.paths)
        return None
    if intent["phase"] in {"draining", "unreadable"}:
        return None
    installed = bundle_build(update.app)
    if intent["phase"] in {"failed", "rolling-back"}:
        rollback_update(update)
        return "rolled back"
    if installed == intent["to"] and intent["phase"] in {"prepared", "downloading", "starting"}:
        try:
            _finish(update, intent)
        except Exception as failure:
            try:
                rollback_update(update)
            except Exception as cleanup:
                failure.add_note(f"going back to build {intent['from']} also failed: {cleanup}")
                raise failure from None
            return "rolled back"
        return "updated"
    if installed == intent["from"] and intent["phase"] in {"saving", "restoring"}:
        back_out_update(update)
    return None


def back_out_update(update: AppUpdate, *, aborted_build: str | None = None) -> None:
    """Return to the unchanged old app: after a failed preparation, or when the prepared build is no longer offered."""
    intent = _require_intent(update)
    if intent["phase"] == "downloading":
        raise UpdateRefused("Mediaforce is handling this download. Reopen the app to finish the update or recover after a failed download.")
    if aborted_build is not None and aborted_build != intent["to"]:
        raise UpdateRefused("Another update is now in progress.")
    if bundle_build(update.app) != intent["from"] or intent["phase"] not in {"draining", "saving", "prepared", "restoring"}:
        raise UpdateRefused("the app was already replaced; finish or roll back the update instead")
    if intent["phase"] != "draining":
        intent["phase"] = "restoring"
        _write_intent(update.support, intent)
        saved = Path(intent["stage"]) / "launch-item.before.plist"
        if saved.exists() and _listener_is_closed(update.port):
            _atomic_write(update.paths.plist, saved.read_bytes())
            start_saved_launch_item(update.paths.plist, recovering=True)
        wait_until_healthy(update.base_url, DEFAULT_STARTUP_TIMEOUT)
    _end(update)


def _finish(update: AppUpdate, intent: dict) -> None:
    """Start the installed candidate through the saved launch item and check it before work resumes. A failure stops
    it and records its build; old code never starts on a database the candidate may have migrated."""
    stage = Path(intent["stage"])
    _require_saved_database(update.config, intent)
    saved = plistlib.loads((stage / "launch-item.before.plist").read_bytes())
    if Path(saved["ProgramArguments"][0]) != update.paths.program:
        raise UpdateRefused("the saved service runs another copy of the app; move this app back to its saved place")
    restarting = intent["phase"] == "starting"
    intent["phase"] = "starting"
    _write_intent(update.support, intent)
    try:
        _verify_signed_bundle(update.app)
        started_at = _utc_now()
        saved, replacements = migrate_launch_item(update.support, saved)
        _atomic_write(update.paths.plist, plistlib.dumps({**saved, "MediaforceAppCodeHash": _bundle_code_hash(update.app),
                                                          "MediaforceAppBuild": bundle_build(update.app)}))
        if not restarting or _listener_is_closed(update.port):
            start_saved_launch_item(update.paths.plist, recovering=restarting)
        wait_until_healthy(update.base_url, DEFAULT_STARTUP_TIMEOUT)
        _require_server(update.base_url, intent["to"], update.config, intent["pending_encode"])
        require_storage_admission(update.base_url, started_at)
    except Exception as exc:
        disable_login_item(update.paths)
        intent.update(phase="failed", failure=str(exc))
        _write_intent(update.support, intent)
        _record_failed_build(update.support, intent["to"])
        raise
    relocate_rollback_items(update.support, replacements, stage)
    _end(update)


def rollback_update(update: AppUpdate) -> str | None:
    """Restore the saved database, app and exact launch item of a failed candidate, keeping each attempt's failed
    copies. The candidate never released work, so nothing it did is lost."""
    intent = _require_intent(update)
    if intent["phase"] not in {"starting", "failed", "rolling-back", INSTALLING}:
        raise UpdateRefused("nothing ran on the new build; cancel the update instead")
    config = update.config
    _require_saved_database(config, intent)
    stage = Path(intent["stage"])
    installed = Path(intent["app"])
    saved_app = stage / MAC_APP_NAME
    restore_app = saved_app_is_needed(stage)
    if restore_app and not usable_saved_app(stage):
        raise UpdateRefused(f"the saved launch item runs {saved_app}, which is missing or damaged; repair forward by "
                            "installing the same or a newer release with --stopped")
    # Every step below is repeatable from the saved pair; an interrupted rollback is run again, from either app copy.
    intent["phase"] = "rolling-back"
    _write_intent(update.support, intent)
    disable_login_item(update.paths)
    wait_for_closed_listener(update.port)
    failed = stage / f"failed-{_utc_now():%Y%m%dT%H%M%S%fZ}"
    failed.mkdir()
    with exclusive_mediaforce_runtime_lock(config, owner_payload={"operation": "update-rollback"}):
        reserve_mediaforce_database_identity(config)
        database = config.paths.db_path
        incoming = database.with_name(f".{database.name}.restoring")
        incoming.unlink(missing_ok=True)
        backup_database(stage / "before.sqlite", incoming)
        for suffix in ("", "-wal", "-shm"):
            if (current := database.with_name(database.name + suffix)).exists():
                current.rename(failed / current.name)
        incoming.rename(database)
    if restore_app:
        incoming_app = installed.with_name(f".{installed.name}.restoring")
        shutil.rmtree(incoming_app, ignore_errors=True)
        _copy_app(saved_app, incoming_app)
        _verify_signed_bundle(incoming_app)
        if installed.exists():
            shutil.move(installed, failed / installed.name)
        incoming_app.rename(installed)
    intent["phase"] = "restoring"
    _write_intent(update.support, intent)
    _atomic_write(update.paths.plist, (stage / "launch-item.before.plist").read_bytes())
    start_saved_launch_item(update.paths.plist)
    wait_until_healthy(update.base_url, DEFAULT_STARTUP_TIMEOUT)
    _end(update)
    return None if restore_app else "rolled back without the app: the saved launch item runs the clone runtime"


def saved_app_is_needed(stage: Path) -> bool:
    return Path(plistlib.loads((stage / "launch-item.before.plist").read_bytes())["ProgramArguments"][0]).name == "mediaforce-server"


def _stage_can_restore(stage: Path | None) -> bool:
    return bool(stage and (stage / "before.sqlite").is_file() and (stage / "launch-item.before.plist").is_file()
                and (not saved_app_is_needed(stage) or usable_saved_app(stage)))


def usable_saved_app(stage: Path) -> bool:
    app = stage / MAC_APP_NAME
    saved = plistlib.loads((stage / "launch-item.before.plist").read_bytes())
    try:
        _verify_signed_bundle(app)
        return _bundle_code_hash(app) == saved.get("MediaforceAppCodeHash")
    except (OSError, LoginItemError):
        return False


def require_update_startup_allowed(database: Path, app: Path) -> None:
    """The server opens the database only when no unfinished update says otherwise."""
    intent = read_update_intent(database.parent)
    if intent and intent.get("database") and intent["database"] != str(database.resolve()):
        raise UpdateRefused("The configured database changed during this update. Restore the original config to continue.")
    if intent is None or intent.get("phase") == "draining":
        return
    if (intent.get("phase"), bundle_build(app)) in {("starting", intent.get("to")), ("restoring", intent.get("from")),
                                                     (INSTALLING, intent.get("to"))}:
        return
    raise UpdateRefused(f"an update to build {intent.get('to')} is {intent.get('phase')}; open Mediaforce to finish it")


def _end(update: AppUpdate) -> None:
    _end_intent(update.support, update.paths)


def _end_intent(support: Path, paths: LoginItemPaths) -> None:
    """Removing the record lifts the hold; every pause a person set was never touched."""
    (support / "runtime" / UPDATE_INTENT_NAME).unlink()
    _remove_update_recovery(paths)


def _remove_update_recovery(paths: LoginItemPaths) -> None:
    try:
        plist = _recovery_plist(paths)
        if plist.exists():
            unload_login_item(plist.stem, _run_command)
            plist.unlink()
    except (LoginItemError, OSError) as exc:
        _logger.warning("Could not remove the update recovery login item: %s", exc)


@dataclass(frozen=True, slots=True)
class ControllerWork:
    dashboard: dict
    release: dict
    running: list[str]
    other_work: list[str]


def _observe_work(base_url: str, database: Path) -> ControllerWork:
    dashboard = _api(base_url, "/api/dashboard?preview_limit=0")
    work = _api(base_url, "/api/release/work")
    counts = work["counts"]
    live_scans = work.get("running_scan_passes", int((dashboard.get("scan_job") or {}).get("status") == "running"))
    calibration = dashboard["calibration_queue"]
    found = (
        (dashboard["encode_queue"]["running_count"], "files are compressing", None),
        (calibration["sample"]["running_count"] + calibration["full"]["running_count"], "samples are running", "samples"),
        (max(counts["unfinished_scan_rows"], live_scans), "library checks are running", "library checks"),
        (counts["active_evidence"], "files are being measured", "file measurements"),
        (_publishing(database), "files are being published", "file publication"),
    )
    return ControllerWork(dashboard, work, [f"{count} {message}" for count, message, _ in found if count],
                          [activity for count, _, activity in found if count and activity])



def _sample_finish_estimates(database: sqlite3.Connection, queues: dict, now: datetime) -> dict[str, str]:
    estimates = {job["job_id"]: ((job.get("progress") or {}).get("estimate") or {}).get("remaining_seconds_high")
                 for lane in ("sample", "full") for job in queues[lane].get("running", [])}
    finishes = {}
    for (job_id,) in database.execute("SELECT job_id FROM calibration_jobs WHERE status IN ('starting', 'running')"):
        seconds = estimates.get(job_id)
        duration = seconds if isinstance(seconds, (float, int)) and seconds > 0 else UNKNOWN_FINISH_ALLOWANCE_SECONDS
        finishes[job_id] = (now + timedelta(seconds=duration)).isoformat()
    return finishes


def _publishing(database: Path) -> int:
    """How many file deliveries, or publishing and cleanup as a whole, are holding their locks right now."""
    held = 0
    for path in (database.resolve().parent / "delivery-locks").glob("*.lock"):
        if path.stem.isdigit():
            with delivery_lock(database, int(path.stem), blocking=False) as acquired:
                held += not acquired
    with archive_activity(database, cleanup=True) as acquired:
        held += not acquired
    return held


def _require_intent(update: AppUpdate) -> dict:
    intent = read_update_intent(update.support)
    if intent is None or intent.get("phase") == "unreadable":
        raise UpdateRefused(f"no readable update record at {update.file(UPDATE_INTENT_NAME)}")
    return intent


def _write_intent(support: Path, intent: dict) -> None:
    (support / "runtime").mkdir(parents=True, exist_ok=True)
    _atomic_write(support / "runtime" / UPDATE_INTENT_NAME, json.dumps(intent, indent=2).encode())


def _failed(update: AppUpdate) -> list[str]:
    try:
        return json.loads(update.file(UPDATE_FAILED_NAME).read_text())
    except FileNotFoundError:
        return []


def _copy_app(source: Path, destination: Path) -> None:
    subprocess.run(["/usr/bin/ditto", str(source), str(destination)], check=True, capture_output=True)
