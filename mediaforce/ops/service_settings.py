from __future__ import annotations

import plistlib
import shutil
import tempfile
import tomllib
from dataclasses import replace
from pathlib import Path

from mediaforce.core.config import MediaforceConfig, load_config
from mediaforce.ops.login_item import _atomic_write
from mediaforce.ops.runtime_install import RuntimeProtectionError, require_private_credentials


def _copy_settings(source: Path, target: Path) -> None:
    if not source.is_file():
        raise RuntimeProtectionError(f"Missing service settings file: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(target, source.read_bytes(), mode=0o600)


def _check_config(source: MediaforceConfig, path: Path) -> None:
    moved = load_config(path)
    expected_paths = replace(source.paths, config_path=moved.paths.config_path, project_root=moved.paths.project_root)
    if (source.raw != moved.raw or expected_paths != moved.paths
            or source.configured_source_root_map != moved.configured_source_root_map
            or any(source.local_media_path(value) != moved.local_media_path(value)
                   for key in ("staging_root", "archive_root") if (value := source.media.get(key)))):
        raise RuntimeProtectionError("Moving the service settings would change a configured path or setting.")


def move_release_settings(support: Path, item: dict) -> dict[str, str]:
    arguments = item["ProgramArguments"]
    releases = support / "runtime/releases"
    home = support / "runtime/service-settings"
    replacements: dict[str, str] = {}
    files: dict[Path, Path] = {}
    for flag, relative in (("--config", Path("config/defaults.toml")), ("--credentials", Path(".env"))):
        if flag not in arguments:
            continue
        source = Path(arguments[arguments.index(flag) + 1])
        if not source.is_relative_to(releases):
            continue
        if source != source.resolve():
            raise RuntimeProtectionError(f"The saved service path is not a direct path: {source}")
        replacements[str(source)] = str(home / relative)
        files[relative] = source
        if flag == "--credentials":
            require_private_credentials(source)
            continue
        includes = tomllib.loads(source.read_text(encoding="utf-8")).get("config", {}).get("include_files", [])
        for name in includes:
            include = Path(name)
            if include.is_absolute() or ".." in include.parts:
                raise RuntimeProtectionError(f"The service settings include a file outside their folder: {include}")
            if (source.parent / include).exists():
                files[relative.parent / include] = source.parent / include
    if not files:
        return {}
    config = Path("config/defaults.toml")
    with tempfile.TemporaryDirectory(dir=home.parent) as temporary:
        staged = Path(temporary) / "service-settings"
        staged.mkdir(mode=0o700)
        for relative, source in files.items():
            _copy_settings(source, staged / relative)
        if config in files:
            _check_config(load_config(files[config]), staged / config)
        if home.exists() or home.is_symlink():
            for relative in files:
                destination = home / relative
                if destination != destination.resolve() or not destination.is_file():
                    raise RuntimeProtectionError(f"Cannot reuse the existing service settings at {destination}")
                if relative == Path(".env"):
                    require_private_credentials(destination)
                if destination.read_bytes() != (staged / relative).read_bytes():
                    raise RuntimeProtectionError(f"Existing service settings differ at {destination}")
            if config in files:
                _check_config(load_config(files[config]), home / config)
        else:
            staged.rename(home)
    return replacements


def relocate_launch_arguments(item: dict, replacements: dict[str, str]) -> dict:
    arguments = list(item["ProgramArguments"])
    if Path(arguments[0]).name == "mediaforce-server":
        for flag in ("--config", "--credentials"):
            if flag in arguments:
                index = arguments.index(flag) + 1
                arguments[index] = replacements.get(arguments[index], arguments[index])
    return {**item, "ProgramArguments": arguments}


def relocate_rollback_items(support: Path, stage: Path, replacements: dict[str, str]) -> None:
    if not replacements:
        return
    if stage.parent != support / "deployments":
        raise RuntimeProtectionError(f"The rollback copy is outside the deployments folder: {stage}")
    current = stage / "launch-item.before.plist"
    others = (support / "deployments").glob("*/launch-item.before.plist")
    for plist in [*(path for path in others if path != current), current]:
        if plist.resolve() != plist:
            raise RuntimeProtectionError(f"Cannot update an indirect rollback copy at {plist}")
        saved = plistlib.loads(plist.read_bytes())
        moved = relocate_launch_arguments(saved, replacements)
        if saved != moved:
            _atomic_write(plist, plistlib.dumps(moved))
