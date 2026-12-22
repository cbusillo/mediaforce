from __future__ import annotations

import hashlib
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import threading
from unittest.mock import patch

import pytest

from mediaforce.ops import engine_runtime
from mediaforce.core.config import load_config
from mediaforce.ops.login_item import LoginItemError, LoginItemPaths, install_login_item, run_login_item_command, verify_bundled_startup
from mediaforce.web.app import _load_project_env_file
from scripts.verify_package_contents import PackageContentsError, verify_package_archives
from scripts import bundle_server
from scripts.bundle_server import verify_native_target


@pytest.fixture
def bundle_paths(tmp_path: Path) -> LoginItemPaths:
    bundle = tmp_path / "Mediaforce.app"
    program = bundle / "Contents/MacOS/mediaforce-server"
    program.parent.mkdir(parents=True)
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    (program.parent / "Mediaforce").write_bytes(b"signed-app-fixture")
    (bundle / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleVersion": "1"}))
    support = tmp_path / "support"
    config = tmp_path / "config/custom.toml"
    config.parent.mkdir()
    config.write_text(
        f'[state]\ndb_path = "{support}/library.sqlite3"\nrun_manifest_dir = "{support}/runs"\n'
        f'web_state_dir = "{support}/web"\n[media]\nsource_roots = {{}}\n'
    )
    return LoginItemPaths(bundle, tmp_path / "home", config)


def test_bundle_service_uses_saved_config_and_writable_directory(bundle_paths: LoginItemPaths) -> None:
    with patch("mediaforce.ops.login_item._require_supported_platform"), patch(
        "mediaforce.ops.login_item._run_command", return_value=subprocess.CompletedProcess([], 0)
    ):
        assert install_login_item(bundle_paths) == "installed"
        assert install_login_item(bundle_paths) == "unchanged"
    payload = plistlib.loads(bundle_paths.plist.read_bytes())
    arguments = payload["ProgramArguments"]
    assert Path(arguments[0]).is_relative_to(bundle_paths.project_root)
    assert Path(arguments[arguments.index("--config") + 1]) == bundle_paths.config_path
    assert Path(payload["WorkingDirectory"]) == bundle_paths.working_directory


def test_bundle_install_cannot_replace_existing_runtime(bundle_paths: LoginItemPaths) -> None:
    bundle_paths.plist.parent.mkdir(parents=True)
    previous = plistlib.dumps({"ProgramArguments": ["/previous/server"]})
    bundle_paths.plist.write_bytes(previous)
    with patch("mediaforce.ops.login_item._require_supported_platform"), patch(
        "mediaforce.ops.login_item._run_command", return_value=subprocess.CompletedProcess([], 0)
    ), pytest.raises(LoginItemError):
        install_login_item(bundle_paths)
    assert bundle_paths.plist.read_bytes() == previous


def test_bundle_signature_failure_preserves_service(bundle_paths: LoginItemPaths) -> None:
    with patch("mediaforce.ops.login_item._require_supported_platform"), patch(
        "mediaforce.ops.login_item._run_command", return_value=subprocess.CompletedProcess([], 1, stderr="invalid signature")
    ), pytest.raises(LoginItemError, match="invalid signature"):
        install_login_item(bundle_paths)
    assert not bundle_paths.plist.exists()


def test_explicit_credentials_supply_environment_defaults(tmp_path: Path) -> None:
    credentials = tmp_path / "saved.env"
    credentials.write_text("MEDIAFORCE_TEST_VALUE=from-saved-path\n")
    with patch.dict(os.environ, {}, clear=True):
        _load_project_env_file(credentials)
        assert os.environ["MEDIAFORCE_TEST_VALUE"] == "from-saved-path"


@pytest.mark.parametrize("explicit", [False, True])
def test_bundled_web_uses_external_credentials_for_the_custom_database(bundle_paths: LoginItemPaths, explicit: bool) -> None:
    from mediaforce.web import app as web_app

    support = bundle_paths.working_directory
    support.mkdir()
    (support / ".env").write_text("MEDIAFORCE_TEST_VALUE=beside-database\n")
    credentials = support / "saved-credentials.env"
    credentials.write_text("MEDIAFORCE_TEST_VALUE=explicit-source\n")
    arguments = ["--config", str(bundle_paths.config_path)]
    if explicit:
        arguments.extend(["--credentials", str(credentials)])
    with patch.dict(os.environ, {}, clear=True), patch(
        "mediaforce.ops.runtime_install.bundled_app_path", return_value=bundle_paths.project_root
    ), patch("mediaforce.ops.login_item.verify_bundled_startup"), patch.object(
        web_app, "DEFAULT_CONFIG_PATH", bundle_paths.home / "legacy/config/defaults.toml"
    ), patch.object(web_app, "create_app", return_value=object()), patch.object(web_app, "MediaforceServer") as server:
        web_app.main(arguments)
        server.return_value.run.assert_called_once()
        assert os.environ["MEDIAFORCE_TEST_VALUE"] == ("explicit-source" if explicit else "beside-database")


def test_app_verifier_checks_defaults_and_rejects_private_files(tmp_path: Path) -> None:
    app = tmp_path / "Mediaforce.app"
    server = app / "Contents/Resources/server/app"
    defaults = server / "mediaforce/package_defaults/defaults.toml"
    defaults.parent.mkdir(parents=True)
    defaults.write_text("[media.source_roots]\n")
    verify_package_archives([app], source_defaults=defaults)
    private = server / ".env"
    private.write_text("TOKEN=private\n")
    with pytest.raises(PackageContentsError, match="forbidden"):
        verify_package_archives([app], source_defaults=defaults)
    private.unlink()
    (server / "outside").symlink_to(tmp_path)
    with pytest.raises(PackageContentsError, match="escapes"):
        verify_package_archives([app], source_defaults=defaults)


def test_native_qualification_parses_dependencies_and_os_versions() -> None:
    commands = "cmd LC_BUILD_VERSION\n minos 15.0.0\n tool LD\n version 27037.1\n"
    library = "/System/Library/Frameworks/Foundation.framework/Foundation"

    def inspect(*arguments: str | Path) -> str:
        if arguments[0] == "lipo":
            return "arm64 x86_64"
        if arguments[1] == "-l":
            return commands + f"cmd LC_LOAD_DYLIB\n cmdsize 80\n name {library} (offset 24)\ncmd LC_RPATH\n cmdsize 40\n path /usr/lib/swift (offset 12)\n"
        raise AssertionError(arguments)

    with patch("scripts.bundle_server.run", side_effect=inspect):
        verify_native_target(Path("Mediaforce"), {"arm64", "x86_64"}, "15.0")
        library = "/Volumes/build/libprivate.dylib"
        with pytest.raises(ValueError):
            verify_native_target(Path("Mediaforce"), {"arm64"}, "15.0")


def test_app_vendor_examples_do_not_hide_current_home_leaks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    app = tmp_path / "Mediaforce.app"
    vendor = app / "Contents/Resources/server/arm64/vendor.py"
    vendor.parent.mkdir(parents=True)
    with patch.object(Path, "home", return_value=Path("/home/private-owner")):
        vendor.write_text('example = "/Users/someone/demo"\n')
        verify_package_archives([app])
        vendor.write_text('generated = "/home/private-owner/private"\n')
        with pytest.raises(PackageContentsError):
            verify_package_archives([app])
        vendor.write_text("safe vendor file")
        binary = app / "Contents/MacOS/Mediaforce"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"\x00/home/private-owner/private\x00")
        with pytest.raises(PackageContentsError):
            verify_package_archives([app])


def test_ci_runner_home_is_allowed_only_in_third_party_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = tmp_path / "Mediaforce.app"
    vendor = app / "Contents/Resources/server/arm64/av/.dylibs/libopus.0.dylib"
    vendor.parent.mkdir(parents=True)
    vendor.write_bytes(b"\x00/Users/runner/work/opus/build\x00")
    binary = app / "Contents/MacOS/Mediaforce"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"safe")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with patch.object(Path, "home", return_value=Path("/Users/runner")):
        verify_package_archives([app])
        binary.write_bytes(b"\x00/Users/runner/work/mediaforce/build\x00")
        with pytest.raises(PackageContentsError):
            verify_package_archives([app])


def test_server_is_signed_with_the_identity_the_app_was_signed_with(tmp_path: Path) -> None:
    leaf = b"new-certificate"
    new = hashlib.sha1(leaf).hexdigest().upper()
    old = "9C79412E9AE3FE6DE14AA7D59BC396A4ABEE11CB"
    listing = (f'  1) {old} "Developer ID Application: Example ({bundle_server.MACOS_SIGNING_TEAM})"\n'
               f'  2) {new} "Developer ID Application: Example ({bundle_server.MACOS_SIGNING_TEAM})"\n')

    def fake_run(*arguments: str | Path, **_options: object) -> str:
        if arguments[0] == "security":
            return listing
        prefix = next(str(arg).split("=", 1)[1] for arg in arguments if str(arg).startswith("--extract-certificates="))
        Path(prefix).with_name("certificate0").write_bytes(leaf)
        return ""

    with patch.object(bundle_server, "run", fake_run):
        assert bundle_server.signing_identity(tmp_path / "Mediaforce.app") == new
        leaf = b"someone-else"
        with pytest.raises(ValueError):
            bundle_server.signing_identity(tmp_path / "Mediaforce.app")


def test_moved_bundle_can_repair_only_the_same_saved_app(bundle_paths: LoginItemPaths) -> None:
    with patch("mediaforce.ops.login_item._require_supported_platform"), patch(
        "mediaforce.ops.login_item._run_command", return_value=subprocess.CompletedProcess([], 0)
    ):
        install_login_item(bundle_paths)
        moved = bundle_paths.project_root.with_name("Moved.app")
        bundle_paths.project_root.rename(moved)
        assert run_login_item_command("install", project_root=moved, home=bundle_paths.home) == 0
        plist = LoginItemPaths(moved, bundle_paths.home).plist
        installed = plistlib.loads(plist.read_bytes())
        assert Path(installed["ProgramArguments"][0]).is_relative_to(moved)
        saved = plist.read_bytes()
        (moved / "Contents/MacOS/Mediaforce").write_bytes(b"different-build")
        assert run_login_item_command("install", project_root=moved, home=bundle_paths.home) == 1
        assert plist.read_bytes() == saved


def test_conflicting_config_is_refused_and_missing_config_does_not_block_disable(bundle_paths: LoginItemPaths) -> None:
    config_path = bundle_paths.config_path
    assert config_path is not None
    with patch("mediaforce.ops.login_item._require_supported_platform"), patch(
        "mediaforce.ops.login_item._run_command", return_value=subprocess.CompletedProcess([], 0)
    ), patch("mediaforce.ops.login_item.disable_login_item") as disable:
        install_login_item(bundle_paths)
        saved = bundle_paths.plist.read_bytes()
        assert run_login_item_command("install", project_root=bundle_paths.project_root, home=bundle_paths.home,
                                      config_path=config_path.with_name("other.toml")) == 1
        assert bundle_paths.plist.read_bytes() == saved
        config_path.unlink()
        assert run_login_item_command("disable", project_root=bundle_paths.project_root, home=bundle_paths.home) == 0
        disable.assert_called_once()


def test_replaced_bundle_refuses_startup_before_database_access(bundle_paths: LoginItemPaths) -> None:
    with patch("mediaforce.ops.login_item._require_supported_platform"), patch(
        "mediaforce.ops.login_item._run_command", return_value=subprocess.CompletedProcess([], 0)
    ):
        install_login_item(bundle_paths)
        verify_bundled_startup(bundle_paths.project_root, home=bundle_paths.home)
        (bundle_paths.program.parent / "Mediaforce").write_bytes(b"replaced-build")
        with pytest.raises(LoginItemError):
            verify_bundled_startup(bundle_paths.project_root, home=bundle_paths.home)


def test_service_reopens_its_update_app_after_it_exits(bundle_paths: LoginItemPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    from mediaforce.ops import controller_deploy as deploy

    info = bundle_paths.project_root / "Contents/Info.plist"
    info.write_bytes(plistlib.dumps({**plistlib.loads(info.read_bytes()), "SUFeedURL": "https://example.invalid/feed"}))
    monkeypatch.setattr("mediaforce.ops.runtime_install.bundled_app_path", lambda: bundle_paths.project_root)
    running = {42: bundle_paths.home / "Other.app"}
    opened: list[list[str]] = []

    def run(command: list[str]) -> subprocess.CompletedProcess[str]:
        if command[0] == "/usr/bin/open":
            opened.append(command)
            running[43] = Path(command[-1])
        rows = "\n".join(f"{pid}\t{app}" for pid, app in running.items())
        return subprocess.CompletedProcess(command, 0, rows, "")

    with (
        patch.object(threading.Thread, "start"),
        patch.object(engine_runtime, "_acquire_background_worker_leadership"),
        patch.object(engine_runtime, "_start_supervised_worker") as worker_start,
        patch.object(deploy, "_run_update_app_command", run),
    ):
        config = load_config(bundle_paths.config_path)
        monkeypatch.delenv("XPC_SERVICE_NAME", raising=False)
        engine_runtime._start_background_workers(config)
        worker_start.assert_not_called()
        monkeypatch.setenv("XPC_SERVICE_NAME", bundle_paths.label)
        engine_runtime._start_background_workers(config)
        worker_start.assert_called_once()
        check = worker_start.call_args.kwargs["process_once_fn"]
        check()
        check()
        assert len(opened) == 1 and running[43] == bundle_paths.project_root
        del running[43]
        check()
        assert len(opened) == 2 and running[43] == bundle_paths.project_root


def test_failed_update_app_launch_warns_once_and_retries(bundle_paths: LoginItemPaths) -> None:
    from mediaforce.ops import controller_deploy as deploy

    app = bundle_paths.project_root
    watch = deploy.UpdateAppWatch(app, bundle_paths.working_directory, live=True)
    running = False
    warnings: list[str] = []

    def run(command: list[str]) -> subprocess.CompletedProcess[str]:
        if command[0] == "/usr/bin/open":
            return subprocess.CompletedProcess(command, 1, "", "launch failed")
        if command[-1] == "list":
            return subprocess.CompletedProcess(command, 0, f"43\t{app}" if running else "", "")
        warnings.append(command[-1])
        return subprocess.CompletedProcess(command, 0, "", "")

    with patch.object(deploy, "_run_update_app_command", run):
        with pytest.raises(LoginItemError, match="launch failed"):
            watch.check()
        assert not warnings
        for _ in range(2):
            with pytest.raises(LoginItemError, match="launch failed"):
                watch.check()
        assert len(warnings) == 1 and "Mediaforce" in warnings[0]
        running = True
        watch.check()
        running = False
        with pytest.raises(LoginItemError, match="launch failed"):
            watch.check()
        assert len(warnings) == 1
        with pytest.raises(LoginItemError, match="launch failed"):
            watch.check()
        assert len(warnings) == 2


def _run_launched_logging_probe(paths: LoginItemPaths, action: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-c", """
import os
import sys
from pathlib import Path
from unittest.mock import patch

from mediaforce.ops import bundled_server
from mediaforce.ops.login_item import LOGIN_ITEM_LOG_ROTATION_BYTES

def write_native_output(*_arguments):
    if sys.argv[3] == "fail":
        raise RuntimeError("startup failed")
    block = b"x" * (256 * 1024)
    for stream, label in ((1, b"stdout"), (2, b"stderr")):
        os.write(stream, b"first " + label + b"\\n")
        for _ in range(4 * LOGIN_ITEM_LOG_ROTATION_BYTES // len(block)):
            remainder = memoryview(block)
            while remainder:
                remainder = remainder[os.write(stream, remainder):]
        os.write(stream, b"last " + label + b"\\n")
    return 0

with patch.object(bundled_server, "bundled_app_path", return_value=Path(sys.argv[1])), patch.object(
    Path, "home", return_value=Path(sys.argv[2])
), patch("mediaforce.web.app.main", write_native_output):
    raise SystemExit(bundled_server.main())
""", str(paths.project_root), str(paths.home), action],
        env={**os.environ, "XPC_SERVICE_NAME": paths.label},
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20, check=False,
    )


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS login item uses the system rotatelogs")
def test_login_item_rotates_native_output_while_the_server_runs(bundle_paths: LoginItemPaths) -> None:
    from mediaforce.ops.login_item import LOGIN_ITEM_LOG_ROTATION_BYTES, active_service_log

    bundle_paths.log_dir.mkdir(parents=True)
    result = _run_launched_logging_probe(bundle_paths, "write")
    assert result.returncode == 0 and result.stderr == b""
    limit = LOGIN_ITEM_LOG_ROTATION_BYTES
    for path, label in ((bundle_paths.stdout_log, b"stdout"), (bundle_paths.stderr_log, b"stderr")):
        slots = [path, path.with_suffix(path.suffix + ".1")]
        assert all(0 < slot.stat().st_size <= limit + 256 * 1024 for slot in slots)
        for slot in slots:
            with slot.open("rb") as stream:
                assert b"first " + label not in stream.read(256 * 1024)
        current = active_service_log(path)
        with current.open("rb") as stream:
            stream.seek(max(0, current.stat().st_size - 32))
            assert stream.read().endswith(b"last " + label + b"\n")


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS login item uses the system rotatelogs")
def test_restart_retains_latest_log_and_records_startup_failure(bundle_paths: LoginItemPaths) -> None:
    from mediaforce.ops.login_item import LOGIN_ITEM_LOG_ROTATION_BYTES, active_service_log

    bundle_paths.log_dir.mkdir(parents=True)
    output_log = bundle_paths.stdout_log
    with output_log.open("wb") as previous:
        previous.seek(LOGIN_ITEM_LOG_ROTATION_BYTES + 1)
        previous.write(b"\nlast stdout before restart\n")
    error_log = bundle_paths.stderr_log
    with error_log.open("wb") as previous:
        previous.truncate(LOGIN_ITEM_LOG_ROTATION_BYTES + 1)
    alternate = error_log.with_suffix(error_log.suffix + ".1")
    alternate.write_text("last event before restart\n", encoding="utf-8")
    active = active_service_log(error_log)
    active.hardlink_to(alternate)

    result = _run_launched_logging_probe(bundle_paths, "fail")
    assert result.returncode == 1 and result.stderr == b""
    assert 0 < output_log.stat().st_size <= LOGIN_ITEM_LOG_ROTATION_BYTES
    with output_log.open("rb") as kept:
        kept.seek(-len(b"last stdout before restart\n"), os.SEEK_END)
        assert kept.read() == b"last stdout before restart\n"
    output = active.read_text(encoding="utf-8")
    assert "last event before restart" in output
    assert "RuntimeError: startup failed" in output


def test_idle_polls_are_quiet_and_failures_log_the_request_path(
        bundle_paths: LoginItemPaths, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str],
) -> None:
    import asyncio
    import logging
    import socket
    from contextlib import closing

    import uvicorn
    from fastapi import HTTPException

    from mediaforce.web import app as web_app

    app = web_app.create_app(bundle_paths.config_path)

    @app.get("/poll")
    def poll() -> dict[str, bool]:
        return {"paused": True}

    @app.get("/unavailable")
    def unavailable() -> None:
        raise HTTPException(status_code=503)

    with patch.object(web_app, "create_app", return_value=app), patch.object(web_app, "MediaforceServer") as server_factory:
        web_app.main(["--config", str(bundle_paths.config_path), "--no-reload"])
    settings: uvicorn.Config = server_factory.call_args.args[0]
    settings.lifespan = "off"

    async def exercise(listener: socket.socket) -> None:
        server = uvicorn.Server(settings)
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.01)
                for path, status in [("/poll", 200)] * 120 + [("/missing?private=1", 404), ("/unavailable", 503)]:
                    reader, writer = await asyncio.open_connection(*listener.getsockname())
                    try:
                        writer.write(f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode())
                        await writer.drain()
                        assert (await reader.read()).startswith(f"HTTP/1.1 {status} ".encode())
                    finally:
                        writer.close()
                        await writer.wait_closed()
        finally:
            server.should_exit = True
            await task

    with closing(socket.socket()) as bound_socket:
        bound_socket.bind(("127.0.0.1", 0))
        asyncio.run(exercise(bound_socket))

    assert capsys.readouterr().out == ""
    warning, error = [record for record in caplog.records if record.name == web_app.LOGGER.name]
    assert warning.levelno == logging.WARNING and all(
        part in warning.getMessage() for part in ("404", "GET", "/missing")
    )
    assert "private=1" not in warning.getMessage()
    assert error.levelno == logging.ERROR and all(
        part in error.getMessage() for part in ("503", "GET", "/unavailable")
    )
