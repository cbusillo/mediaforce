import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_app_computers import _payload as computers_payload

from mediaforce import remote
from mediaforce.core.db import open_db
from mediaforce.hosts import managed_tools as tools
from mediaforce.hosts import tool_versions
from mediaforce.hosts import worker_tools as worker
from mediaforce.hosts.types import HostSetupResult


VERSIONS = {"ffmpeg": "9.0", "ffprobe": "9.0", "ab-av1": "0.11", "svt-av1": "4.3", "opus": "1.6", "libvmaf": "3.2"}


def test_library_drift_blocks_even_when_both_program_versions_match() -> None:
    issue = tools.version_issue(VERSIONS, {**VERSIONS, "libvmaf": "3.0"})
    assert "3.0" in issue and "3.2" in issue
    assert not tools.version_issue(VERSIONS, VERSIONS)


def test_update_waits_for_the_current_file() -> None:
    execute = Mock()
    result = tools.update_when_idle(busy=lambda: True, execute=execute)
    assert not result.ok and "file" in result.message
    execute.assert_not_called()


def test_failed_verification_restores_previous_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old, candidate = tmp_path / "previous", tmp_path / "candidate"
    old.mkdir()
    candidate.mkdir()
    current = tmp_path / "current"
    current.symlink_to(old)
    seen = []

    def previous_versions(_programs: list[str]) -> dict[str, str]:
        seen.append(current.resolve())
        return VERSIONS

    monkeypatch.setattr(tool_versions, "running_versions", previous_versions)

    def verify() -> None:
        seen.append(current.resolve())
        if current.resolve() == candidate:
            raise RuntimeError("sound check failed")

    with pytest.raises(RuntimeError, match="previous"):
        worker.activate(current, candidate, VERSIONS, verify)
    assert current.resolve() == old and seen == [candidate, old]


def test_pinned_ffmpeg_refused_before_homebrew_installs(tmp_path: Path) -> None:
    run = Mock(return_value="ffmpeg-full\n")
    with pytest.raises(RuntimeError, match="pinned"):
        worker.install_mac(tmp_path, VERSIONS, {}, {"ffmpeg"}, run)
    assert [call.args[0] for call in run.call_args_list] == [["brew", "list", "--pinned"]]


@pytest.mark.parametrize(("valid_reply", "bottle", "update_video"), [
    (True, True, False), (True, False, False), (True, True, True), (False, False, False),
])
def test_private_homebrew_checks_the_version_and_installs_only_the_missing_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valid_reply: bool, bottle: bool, update_video: bool
) -> None:
    private = tmp_path / "homebrew"
    info = {"formulae": [{"name": "ab-av1", "versions": {"stable": VERSIONS["ab-av1"]}}]}
    needed = {"ab-av1"}
    if update_video:
        needed.add("ffmpeg")
        info["formulae"].append({"name": "ffmpeg-full", "versions": {"stable": VERSIONS["ffmpeg"]}})
    reply = json.dumps(info) if valid_reply else "package information unavailable"
    monkeypatch.setattr(worker.os, "environ", worker.os.environ.copy())

    def run(command: list[str]) -> str:
        if "--prefix" in command:
            return str(private)
        if "info" in command:
            script = "import sys; print('Pouring portable Ruby', file=sys.stderr); print(sys.argv[1])"
            return worker.run_command([sys.executable, "-c", script, reply])
        if "--cache" in command:
            return "ab-av1.arm64.bottle.tar.gz" if bottle else "ab-av1.tar.gz"
        if "install" in command:
            if update_video and "--ignore-dependencies" in command:
                raise tool_versions.ToolUpdateError("FFmpeg needs its libraries.")
            if not bottle and "--ignore-dependencies" in command:
                raise tool_versions.ToolUpdateError("Building ab-av1 from source requires Rust.")
            if bottle and not update_video and "--ignore-dependencies" not in command:
                raise tool_versions.ToolUpdateError("The FFmpeg dependency needs a compiler on this Mac.")
            binary = private / "opt/ab-av1/bin/ab-av1"
            binary.parent.mkdir(parents=True)
            binary.touch()
        return ""

    sources = {name: {"revision": "HEAD"} for name in needed}
    if valid_reply:
        worker.install_mac(tmp_path, VERSIONS, sources, needed, run)
        assert (tmp_path / "bin/ab-av1").is_file()
    else:
        with pytest.raises(tool_versions.ToolUpdateError) as error:
            worker.install_mac(tmp_path, VERSIONS, sources, needed, run)
        assert error.value.detail and "ab-av1" in error.value.detail


def test_missing_build_program_names_what_the_computer_needs(tmp_path: Path) -> None:
    with pytest.raises(tool_versions.ToolUpdateError, match="cmake"):
        worker.run_command([str(tmp_path / "cmake"), "--build", "."])


def test_only_worker_explanations_reach_computers(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(tools, "controller_sources", lambda _: {})
    result = tools.update_worker({}, VERSIONS, Mock(return_value=subprocess.CompletedProcess([], 255, "", "raw-ssh-error")))
    assert result.failure_kind == "update_failed"
    assert "raw-ssh-error" not in result.message
    package = "opus"
    error = worker.homebrew_failure(["info", package], "Command Line Tools (CLT) does not support macOS")
    code = worker.report_update_error(error)
    stdout = "shell startup output\n" + capsys.readouterr().out
    result = tools.update_worker({}, VERSIONS, Mock(return_value=subprocess.CompletedProcess([], code, stdout, "build log")))
    assert result.message == str(error) and package not in result.message
    assert result.message != str(worker.homebrew_failure(["info", package], ""))
    assert result.detail and package in result.detail


def test_linked_package_release_identifies_a_patch_with_an_older_runtime_version(tmp_path: Path) -> None:

    binary = tmp_path / "lib" / "libvmaf.3.dylib"
    binary.parent.mkdir()
    binary.touch()
    package = {"packages": [{"name": "libvmaf", "versionInfo": "3.2.1"}]}
    (tmp_path / "sbom.spdx.json").write_text(json.dumps(package), encoding="utf-8")
    assert tool_versions.linked_versions(f"loaded {binary}") == {"libvmaf": "3.2.1"}


def test_interrupted_switch_refuses_work_even_with_matching_versions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_versions, "TOOLS_DIRECTORY", tmp_path)
    monkeypatch.setattr(tool_versions, "running_versions", lambda _: VERSIONS)
    (tmp_path / "pending").write_text("null", encoding="utf-8")
    assert json.loads(tool_versions.probe_record())["pending"]


def test_interrupted_switch_restores_previous_selection_before_attempting_a_new_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = tmp_path / "old"
    previous.mkdir()
    current = tmp_path / "current"
    current.symlink_to(tmp_path / "unverified")
    pending = tmp_path / "pending"
    pending.write_text(json.dumps({"previous": str(previous), "versions": VERSIONS}), encoding="utf-8")
    monkeypatch.setattr(tool_versions, "TOOLS_DIRECTORY", tmp_path)
    monkeypatch.setattr(tool_versions, "running_versions", lambda _: VERSIONS)
    monkeypatch.setattr(worker, "ensure_idle", lambda: None)
    with pytest.raises(RuntimeError, match="interrupted"):
        worker.update({**VERSIONS, "ab-av1": "0.12"}, {}, [])
    assert current.resolve() == previous and not pending.exists()


def test_candidate_cannot_take_work_until_the_new_tools_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    previous = {**VERSIONS, "ab-av1": "0.10"}
    existing = tmp_path / "installed"
    existing.mkdir()
    for name in tool_versions.PROGRAMS:
        (existing / name).touch()
    root = tmp_path / "managed"
    current = root / "current"
    monkeypatch.setattr(tool_versions, "TOOLS_DIRECTORY", root)
    monkeypatch.setattr(worker.shutil, "which", lambda program: str(existing / program))
    monkeypatch.setattr(worker, "ensure_idle", Mock(side_effect=[None, BlockingIOError("busy"), None]))
    monkeypatch.setattr(worker.time, "sleep", lambda _: None)
    monkeypatch.setattr(worker.sys, "platform", "linux")

    def install(prefix: Path, _sources: dict, needed: set[str]) -> None:
        assert needed == {"ab-av1"}
        (prefix / "bin/ab-av1").touch()

    def inspect(programs: list[str]) -> dict[str, str]:
        return VERSIONS if current.is_symlink() or Path(programs[-1]).is_absolute() else previous

    def check(_quality: list[str]) -> None:
        assert (root / "pending").is_file()
        if current.is_symlink():
            raise tool_versions.ToolUpdateError("test sound could not be decoded")

    monkeypatch.setattr(worker, "install_linux", install)
    monkeypatch.setattr(tool_versions, "running_versions", inspect)
    monkeypatch.setattr(worker, "self_test", check)
    with pytest.raises(RuntimeError, match="Restored the previous media tools.*sound"):
        worker.update(VERSIONS, {}, [])
    assert not current.is_symlink() and not (root / "pending").exists()
    assert all((existing / name).is_file() for name in tool_versions.PROGRAMS)


def test_fresh_readiness_holds_an_otherwise_capable_computer_after_library_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = Mock()
    config.explicit_source_root_map_for_host.return_value = {}
    host = {"host": "test@version-drift.invalid", "media_access": "stream", "capabilities": ["encode_queue"]}
    versions = VERSIONS.copy()
    picture_sound = True
    pending = False

    def probe(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        reply = [
            "tool|ffmpeg|1",
            "tool|ffmpeg_libsvtav1|1",
            "tool|ffmpeg_videotoolbox|0",
            "tool|ffmpeg_libvmaf|1",
            "tool|ffmpeg_xpsnr|1",
            "tool|ab_av1|1",
            "meta|platform|linux",
            "meta|managed_tools|" + json.dumps({"versions": versions, "pending": pending}),
        ]
        reply.extend([f"tool|ffmpeg_picture_sound|{int(picture_sound)}", "tool|ffmpeg_libvmaf_usable|1"])
        return subprocess.CompletedProcess([], 0, stdout="\n".join(reply), stderr="")

    monkeypatch.setattr(tools, "controller_versions", lambda: VERSIONS)
    monkeypatch.setattr(remote, "_run_remote_status_probe", probe)
    monkeypatch.setattr(remote, "_learn_remote_wake_mac", lambda *_: None)
    assert remote.probe_host_status(config, host).available
    versions["libvmaf"] = "3.0"
    status = remote.probe_host_status(config, host)
    assert not status.available and status.can_update_tools
    assert status.detail and "libvmaf" in status.detail
    package = "libvmaf"
    error = worker.homebrew_failure(["info", package], "")
    failure = HostSetupResult(False, str(error), detail=error.detail, failure_kind="update_failed")
    monkeypatch.setattr(tools, "update_result", lambda *_: failure)
    failure.failure_kind = None
    assert not remote.probe_host_status(config, host).available
    failure.failure_kind = "update_failed"
    status = remote.probe_host_status(config, host)
    assert status.available and status.can_update_tools
    assert not status.issues and status.tool_message
    assert failure.message in status.tool_message and package not in status.tool_message
    with open_db(tmp_path / "library.sqlite3") as connection:
        row = computers_payload(connection, tmp_path, asdict(status))["computers"][0]
    assert row["tool_message"] == status.tool_message and row["tool_detail"] == error.detail
    pending = True
    held = remote.probe_host_status(config, host)
    assert not held.available and held.tool_detail == error.detail
    assert held.tool_message and held.tool_message.startswith(failure.message) and held.tool_message != failure.message
    assert held.tool_message != status.tool_message
    pending = False
    versions.update(VERSIONS)
    picture_sound = False
    status = remote.probe_host_status(config, host)
    assert not status.available and status.can_update_tools and status.repair_video_tools


def test_failed_build_retries_automatically_and_retry_connection_can_shortcut_the_delay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, status = Mock(), Mock(key="fixture.invalid", tool_target=VERSIONS)
    config.paths.db_path = tmp_path / "db"
    clock = Mock(return_value=0)
    monkeypatch.setattr(tools.time, "monotonic", clock)
    monkeypatch.setattr(tools, "host_is_busy", lambda *_: False)
    update = Mock(side_effect=[HostSetupResult(False, f"Build failed in {tmp_path / str(attempt)}.",
                                               failure_kind="update_failed") for attempt in range(4)])
    monkeypatch.setattr(tools, "update_worker", update)
    monkeypatch.setattr(tools.threading, "Thread", lambda target, **_: Mock(start=target))
    host = {"host": status.key}
    for moment in (0, 301, 602):
        clock.return_value = moment
        tools.request_update(config, host, status, Mock())
    assert update.call_count == 2
    clock.return_value += 24 * 60 * 60
    tools.request_update(config, host, status, Mock())
    assert update.call_count == 3
    failed = tools.update_result(config, status.key, VERSIONS)
    assert failed and failed.failure_kind == "update_failed"
    tools.request_update(config, host, status, Mock(), requested=True)
    assert update.call_count == 4


def test_retirement_keeps_rollback_and_libraries_shared_with_an_older_build(tmp_path: Path) -> None:
    root = tmp_path / "tools"
    bundles = [root / f"ffmpeg-{index}" for index in range(4)]
    for bundle in bundles:
        (bundle / "bin").mkdir(parents=True)
        (bundle / ".mediaforce-build").touch()
    (bundles[0] / "bin/ffmpeg").touch()
    (bundles[2] / "bin/ffmpeg").symlink_to(bundles[0] / "bin/ffmpeg")
    (root / "current").symlink_to(bundles[2])
    (root / "previous").symlink_to(bundles[1])
    worker.retire_unused_builds(root)
    assert (root / "current/bin/ffmpeg").is_file() and (root / "previous").is_dir()
    assert not bundles[3].exists()


def test_failed_homebrew_install_names_the_step_and_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = subprocess.CompletedProcess([], 1, "", "Error: Your Command Line Tools (CLT) does not support macOS 27.")
    monkeypatch.setattr(worker.subprocess, "run", Mock(return_value=failed))
    with pytest.raises(tool_versions.ToolUpdateError, match="install ab-av1.*Command Line Tools"):
        worker.run_command(["/private/build/bin/brew", "install", "--ignore-dependencies", "ab-av1"])
