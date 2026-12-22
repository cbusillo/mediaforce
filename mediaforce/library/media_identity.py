from pathlib import PurePosixPath
from typing import Any

from mediaforce.library.candidate_selection import SEASON_PATTERN


def season_identity(prefix: str) -> dict[str, Any]:
    parts = PurePosixPath(prefix).parts
    match = SEASON_PATTERN.match(parts[2]) if len(parts) >= 3 else None
    return {
        "prefix": prefix,
        "show_prefix": "/".join(parts[:2]),
        "show": parts[1] if len(parts) >= 2 else prefix,
        "season_folder": parts[2] if len(parts) >= 3 else None,
        "season": int(match.group(1)) if match else None,
    }


def file_identity(prefix: str, title: str, media_type: str) -> dict[str, Any]:
    return {"prefix": prefix, "show": title, "show_prefix": "/".join(prefix.split("/")[:2]) if media_type == "movie" else prefix,
            "media_type": media_type, "season": None, "season_folder": None}
