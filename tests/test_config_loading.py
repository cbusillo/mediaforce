from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

import pytest

from mediaforce.core import config as config_module
from mediaforce.core.config import load_config

BASE_SETTINGS = """
[config]
include_files = ["local.toml"]
[state]
db_path = "state/library.sqlite3"
run_manifest_dir = "state/runs"
[media]
[video]
max_height = 1080
"""


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "config" / "defaults.toml"
    path.parent.mkdir()
    path.write_text(BASE_SETTINGS)
    return path


def _save_runtime_settings(config_path: Path, payload: object) -> Path:
    path = load_config(config_path).paths.runtime_settings_path
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(payload))
    return path


def test_unchanged_settings_are_merged_once(config_path: Path) -> None:
    _save_runtime_settings(config_path, {"video": {"max_height": 720}})
    with mock.patch.object(config_module, "_merge_runtime_settings", wraps=config_module._merge_runtime_settings) as merge:
        loaded = [load_config(config_path).video["max_height"] for _ in range(3)]

    assert loaded == [720, 720, 720]
    assert merge.call_count == 1


def test_changing_loaded_settings_never_reaches_the_next_load(config_path: Path) -> None:
    _save_runtime_settings(config_path, {"folder_policy_overrides": [{"path_prefix": "tv/Show", "video": {"max_height": 480}}]})
    changed = load_config(config_path)
    changed.video["max_height"] = 1
    changed.raw["overrides"][0]["video"]["max_height"] = 1

    fresh = load_config(config_path)

    assert fresh.video["max_height"] == 1080
    assert fresh.raw["overrides"][0]["video"]["max_height"] == 480


def test_saved_change_applies_even_when_size_and_time_match(config_path: Path) -> None:
    path = _save_runtime_settings(config_path, {"video": {"max_height": 720}})
    before = path.stat()
    assert load_config(config_path).video["max_height"] == 720

    path.write_text(json.dumps({"video": {"max_height": 480}}))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    assert load_config(config_path).video["max_height"] == 480


def test_included_file_applies_when_added_edited_and_removed(config_path: Path) -> None:
    included = config_path.parent / "local.toml"
    heights = [load_config(config_path).video["max_height"]]
    for height in (720, 480):
        included.write_text(f"[video]\nmax_height = {height}\n")
        heights.append(load_config(config_path).video["max_height"])
    included.unlink()
    heights.append(load_config(config_path).video["max_height"])

    assert heights == [1080, 720, 480, 1080]


def test_broken_runtime_settings_keep_failing_until_repaired(config_path: Path) -> None:
    path = _save_runtime_settings(config_path, ["not", "settings"])
    for _ in range(2):
        with pytest.raises(ValueError, match="must be a JSON object"):
            load_config(config_path)
    path.write_text("{}")

    assert load_config(config_path).video["max_height"] == 1080
