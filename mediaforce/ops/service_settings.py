from __future__ import annotations

import logging
import plistlib
import shutil
import tomllib
from dataclasses import replace
from pathlib import Path

from mediaforce.core.config import MediaforceConfig, load_config
from mediaforce.ops.login_item import _atomic_write
from mediaforce.ops.runtime_install import RuntimeProtectionError, require_private_credentials, saved_file_arguments


LOGGER = logging.getLogger(__name__)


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
    config = Path("config/defaults.toml")
    for flag, index in saved_file_arguments(item).items():
        relative = config if flag == "--config" else Path(".env")
        source = Path(arguments[index])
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
    if home.exists() or home.is_symlink():
        for relative, source in files.items():
            destination = home / relative
            if destination != destination.resolve() or not destination.is_file():
                raise RuntimeProtectionError(f"Cannot reuse the existing service settings at {destination}")
            if relative == Path(".env"):
                require_private_credentials(destination)
            if destination.read_bytes() != source.read_bytes():
                raise RuntimeProtectionError(f"Existing service settings differ at {destination}")
        if config in files:
            _check_config(load_config(files[config]), home / config)
        return replacements

    staged = home.with_name(".service-settings.incoming")
    if staged.exists():
        shutil.rmtree(staged)
    staged.mkdir(mode=0o700)
    try:
        for relative, source in files.items():
            _copy_settings(source, staged / relative)
        if config in files:
            _check_config(load_config(files[config]), staged / config)
        staged.rename(home)
    finally:
        if staged.exists():
            shutil.rmtree(staged)
    return replacements


def relocate_launch_arguments(item: dict, replacements: dict[str, str]) -> dict:
    arguments = list(item["ProgramArguments"])
    if Path(arguments[0]).name == "mediaforce-server":
        for index in saved_file_arguments(item).values():
            arguments[index] = replacements.get(arguments[index], arguments[index])
    return {**item, "ProgramArguments": arguments}


def migrate_launch_item(support: Path, saved: dict) -> tuple[dict, dict[str, str]]:
    try:
        replacements = move_release_settings(support, saved)
    except (OSError, RuntimeProtectionError, ValueError) as exc:
        LOGGER.warning("Keeping the service's existing settings for this update: %s", exc)
        return saved, {}
    return relocate_launch_arguments(saved, replacements), replacements


def relocate_rollback_items(support: Path, replacements: dict[str, str], current: Path) -> None:
    if not replacements:
        return
    items = (support / "deployments").glob("*/launch-item.before.plist")
    for plist in sorted(items, key=lambda path: path.parent == current):
        try:
            if plist.resolve() != plist:
                raise RuntimeProtectionError(f"Indirect rollback copy: {plist}")
            saved = plistlib.loads(plist.read_bytes())
            moved = relocate_launch_arguments(saved, replacements)
            if saved != moved:
                _atomic_write(plist, plistlib.dumps(moved))
        except Exception as exc:
            LOGGER.warning("Keep the old checkout for the rollback copy at %s: %s", plist, exc)
