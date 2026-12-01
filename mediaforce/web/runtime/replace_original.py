import hashlib
import json
import os
import time
from pathlib import Path, PurePosixPath
from typing import Any

import av
from sqlalchemy import select, update

from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient, open_db
from mediaforce.core.db_tables import library_items
from mediaforce.core.file_integrity import rename_exclusive
from mediaforce.core.type_defs import object_dict
from mediaforce.core.utils import content_version_fingerprint, file_fingerprint, timestamp
from mediaforce.encoding.delivery_lock import delivery_lock
from mediaforce.encoding.dispatch_coordination import locked_encode_dispatch
from mediaforce.library.evidence_state import library_item_source_fingerprint
from mediaforce.library.movie_workflow import classify_movie_path
from mediaforce.library.scanner import VIDEO_EXTENSIONS
from mediaforce.library.picture_damage import check_picture
from mediaforce.library.replacement_service import FileService, ReplacementRefused, radarr_ignores_video
from mediaforce.library.replacement_state import record_movie_search, record_replacement, replacement_requests, replacement_state
from mediaforce.library.service_keys import KeyStore, service_key
from mediaforce.library.source_evidence import pending_source_operation
from mediaforce.web.runtime.app_item import item_payload
from mediaforce.web.runtime.folder_actions import active_encode_library_item_ids

# A network share can keep showing a file for a few seconds after the service removed it.
REMOVAL_VISIBLE_SECONDS = 20.0


def _check_original(item: dict[str, Any], path: Path) -> None:
    stat = path.stat()
    if (file_fingerprint(Path(item["source_path"]), stat, item["duration_seconds"]) != item["fingerprint"]
            or (item["content_version_fingerprint"] and content_version_fingerprint(path, stat) != item["content_version_fingerprint"])):
        raise ReplacementRefused("This file has changed. Scan the library again before replacing it.")


def replace_original(config: MediaforceConfig, prefix: str, item_id: int, fingerprint: str, keys: KeyStore,
                     *, confirmation: str | None, search_only: bool = False, purpose: str = "damaged") -> dict[str, Any]:
    try:
        with delivery_lock(config.paths.db_path, item_id, blocking=False) as acquired:
            if not acquired:
                raise ReplacementRefused("This file is being worked on. Try again when it finishes.")
            with open_db(config.paths.db_path) as connection:
                return _replace(connection, config, prefix, item_id, fingerprint, keys, confirmation, search_only, purpose)
    except ReplacementRefused as exc:
        return {"ok": False, "message": str(exc)}
    except (OSError, ValueError, KeyError, TypeError):
        return {"ok": False, "message": "Mediaforce couldn’t verify the file or the service’s answer. Try again."}


def _replace(connection: DBClient, config: MediaforceConfig, prefix: str, item_id: int, fingerprint: str, keys: KeyStore,
             confirmation: str | None, search_only: bool, purpose: str) -> dict[str, Any]:
    row = connection.execute(select(library_items).where(library_items.c.id == item_id, library_items.c.rel_path == prefix)).mappings().first()
    item = object_dict(row)
    if not item or not fingerprint or library_item_source_fingerprint(item) != fingerprint:
        raise ReplacementRefused("This file has changed. Open it again before replacing it.")
    service = {"tv": "sonarr", "movie": "radarr"}.get(config.library_type_map.get(item["media_root"], ""))
    if not service or item["media_root"] not in config.source_root_map:
        raise ReplacementRefused("Only episodes and movies in a working library can be replaced.")
    extra = purpose in {"remove_extra", "add_beside"}
    if (extra and service != "radarr") or (not extra and purpose != "damaged"):
        raise ReplacementRefused("Open the movie folder again and choose what to do.")
    settings = object_dict(config.metadata.get(service))
    key = service_key(service, settings, keys)
    address = str(settings.get("base_url") or "")
    if not key or not address:
        raise ReplacementRefused(f"Enter the {service.title()} address and key in Settings → Connected services.")
    client = FileService(service, address, key)
    title = "/".join(PurePosixPath(prefix).parts[:2])
    page = item_payload(config, title if extra else prefix, sound=lambda _prefix: None)
    file = next((f for f in (page or {}).get("files", []) if f["library_item_id"] == item_id), {})
    path = Path(item["source_path"])
    root = config.source_root_map[item["media_root"]]
    relative = path.relative_to(root)
    if extra:
        if PurePosixPath(item["media_root"], relative).as_posix() != prefix:
            raise ReplacementRefused("Scan the movie folder again before changing this file.")
    if purpose == "add_beside":
        if file.get("extra_fingerprint") != fingerprint or (search_only and (page or {}).get("missing_movie") != "movie_requested"):
            raise ReplacementRefused("Open the movie folder again before searching.")
        _check_movie_folder(root, relative, item["media_root"], loose_files=() if search_only else None)
        return _add_beside(connection, client, item, path, relative, search_only=search_only)

    plan = replacement_requests(connection, [item_id]).get(item_id)
    state = replacement_state(plan, fingerprint, item["missing_since"] is not None)
    if search_only and state not in {"deleted", "searched"}:
        raise ReplacementRefused("This file is no longer missing. Open the item again.")
    if plan and state in {"prepared", "deleted", "searched"}:
        if plan.get("purpose", "damaged") != purpose:
            raise ReplacementRefused("Open the item again to continue its current replacement.")
        if state == "searched" and not search_only:
            return {"ok": True}
        if (plan["address"], plan["service"]) != (address, service):
            raise ReplacementRefused("Reconnect the server that started this replacement.")
    else:
        plan = None

    if file.get("extra_fingerprint" if extra and not plan else "replace_fingerprint") != fingerprint:
        raise ReplacementRefused("This file is no longer waiting to be replaced. Open the title again.")
    if extra and (not plan or (root / relative.parts[0]).exists()):
        _check_movie_folder(root, relative, item["media_root"], loose_files=() if search_only else (path,))
    if not plan:
        _check_original(item, path)
        plan = client.find_file(PurePosixPath(relative), item["size_bytes"], movie_folder_only=extra)
        if extra:
            plan["purpose"] = purpose
        plan["fingerprint"] = fingerprint
    reviewed = {k: v for k, v in plan.items() if k not in {"state", "updated_at", "event_id"}}
    if search_only:
        reviewed["search_only"] = plan["event_id"]
    token = hashlib.sha256(json.dumps(reviewed, sort_keys=True).encode()).hexdigest()
    if confirmation is None:
        return {"ok": True, "confirmation": token, "target": f"{service.title()} at {address}: {plan['path']}"}
    if confirmation != token:
        raise ReplacementRefused("The server’s file changed. Open Replace again to review it.")
    if "state" not in plan and not extra:
        try:
            picture = check_picture(path, item["duration_seconds"] or 0)
        except av.FFmpegError:
            raise ReplacementRefused("Mediaforce couldn’t read the original to check it. Try again.") from None
        if picture.state != "damaged":
            raise ReplacementRefused("The latest picture check found no evidence that this file is broken. The original was kept.")
        record_replacement(connection, item_id, plan, "prepared")
    if state not in {"deleted", "searched"}:
        try:
            with locked_encode_dispatch(connection):
                _remove_reviewed_file(connection, client, item, path, root, plan)
        except BlockingIOError:
            raise ReplacementRefused("Mediaforce is starting other work. Try again in a moment.") from None
    try:
        if extra:
            _search_missing_movie(client, plan["command"]["movieIds"][0])
        else:
            client.search(plan["command"])
    except ReplacementRefused:
        removed = "extra" if extra else "original"
        raise ReplacementRefused(f"The {removed} was removed. Choose Search again to ask {service.title()} for a new copy.") from None
    record_replacement(connection, item_id, plan, "searched")
    return {"ok": True}


def _check_file_idle(connection: DBClient, item: dict[str, Any]) -> None:
    item_id = item["id"]
    active = active_encode_library_item_ids(connection, item["rel_path"])
    if active is None or item_id in active or pending_source_operation(connection, item_id):
        raise ReplacementRefused("This file is being worked on. Try again when it finishes.")


def _check_movie_folder(root: Path, relative: Path, root_key: str, *, loose_files: tuple[Path, ...] | None = None) -> None:
    if len(relative.parts) < 2 or ".." in relative.parts or (root / relative).resolve() != root.resolve() / relative:
        raise ReplacementRefused("Scan this movie folder again before changing it.")
    folder = root / relative.parts[0]
    for directory, dirs, names in folder.walk(on_error=_raise_walk_error):
        for name in [*dirs, *names]:
            path = directory / name
            if path.is_symlink() and (path.is_dir() or path.suffix.lower() in VIDEO_EXTENSIONS):
                raise ReplacementRefused("Mediaforce couldn’t verify every file in this movie folder.")
            if path.suffix.lower() in VIDEO_EXTENSIONS:
                membership = classify_movie_path(f"{root_key}/{path.relative_to(root)}", root=root_key)
                if membership is None or membership.role != "extra":
                    raise ReplacementRefused("Another file has arrived. Scan the movie folder again.")
                if loose_files is not None and path not in loose_files and not radarr_ignores_video(path.relative_to(folder)):
                    raise ReplacementRefused(f"Radarr could replace {path.name} when the movie arrives. Choose Add beside for that extra first.")


def _raise_walk_error(error: OSError) -> None:
    raise error


def _add_beside(connection: DBClient, client: FileService, item: dict[str, Any], path: Path,
                relative: Path, *, search_only: bool) -> dict[str, Any]:
    movie = client.movie_folder(PurePosixPath(relative))
    movie_id = movie["id"]
    if search_only:
        _search_missing_movie(client, movie_id)
        return {"ok": True}
    tracked = client.movie_files(movie_id)
    remote_path = str(PurePosixPath(movie["path"], *relative.parts[1:]))
    root = path.parents[len(relative.parts) - 1]
    if len(tracked) > 1 or (tracked and tracked[0]["path"] == remote_path and tracked[0]["size"] != item["size_bytes"]):
        raise ReplacementRefused("Radarr’s file doesn’t match. Scan the folder and open it again.")
    if tracked and tracked[0]["path"] != remote_path:
        old_relative = PurePosixPath(tracked[0]["path"]).relative_to(movie["path"])
        if ".." in old_relative.parts:
            raise ReplacementRefused("Radarr lists a file outside the movie folder.")
        sibling = root / relative.parts[0] / old_relative
        if sibling.exists() and (not sibling.is_file() or sibling.stat().st_size != tracked[0]["size"]):
            raise ReplacementRefused("Radarr’s file doesn’t match. Scan the folder and open it again.")
    extras = root / relative.parts[0] / "Extras"
    kept_path = path if radarr_ignores_video(PurePosixPath(*relative.parts[1:])) else extras / path.name
    with locked_encode_dispatch(connection):
        _check_file_idle(connection, item)
        if path != kept_path and path.exists():
            _check_original(item, path)
            extras.mkdir(exist_ok=True)
            _move_extra(path, kept_path)
        _check_original(item, kept_path)
    try:
        _check_movie_folder(root, kept_path.relative_to(root), item["media_root"], loose_files=())
        client.rescan_movie(movie_id)
        _check_movie_folder(root, kept_path.relative_to(root), item["media_root"], loose_files=())
        _search_missing_movie(client, movie_id)
    except ReplacementRefused as exc:
        raise ReplacementRefused(f"{kept_path.name} was kept in {kept_path.parent.name}. {exc}") from None
    record_movie_search(connection, item["id"])
    return {"ok": True}


def _search_missing_movie(client: FileService, movie_id: int) -> None:
    if client.movie_files(movie_id):
        raise ReplacementRefused("Radarr still lists a movie file. The extra was kept. Scan the folder before searching again.")
    client.movie_command({"name": "MoviesSearch", "movieIds": [movie_id]})


def _move_extra(path: Path, destination: Path) -> None:
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    source_dir = os.open(path.parent, flags)
    try:
        dest_dir = os.open(destination.parent, flags)
        try:
            rename_exclusive(source_directory_descriptor=source_dir, source_name=path.name,
                             destination_directory_descriptor=dest_dir, destination_name=destination.name)
        finally:
            os.close(dest_dir)
    except FileExistsError:
        raise ReplacementRefused("An extra with that name already exists in Extras. Both files were kept.") from None
    finally:
        os.close(source_dir)


def _remove_reviewed_file(connection: DBClient, client: FileService,
                         item: dict[str, Any], path: Path, root: Path, plan: dict[str, Any]) -> None:
    item_id = item["id"]
    _check_file_idle(connection, item)
    resource = f"{client.file_resource}/{plan['file_id']}"
    remote = client.request("GET", resource, allow_missing=True)
    if remote is None and plan.get("purpose") == "remove_extra" and "state" not in plan:
        raise ReplacementRefused("The service no longer lists this file. Scan the library again.")
    if remote is not None:
        _check_original(item, path)
        if remote["id"] != plan["file_id"] or (remote["path"], remote["size"]) != (plan["path"], plan["size"]):
            raise ReplacementRefused("The server’s file changed. Scan the library again.")
        if plan.get("purpose") == "remove_extra":
            _check_movie_folder(root, path.relative_to(root), item["media_root"], loose_files=(path,))
        if plan.get("purpose") == "remove_extra" and "state" not in plan:
            record_replacement(connection, item_id, plan, "prepared")
        client.request("DELETE", resource)
    if _still_present(path, wait_seconds=REMOVAL_VISIBLE_SECONDS if remote is not None else 0):
        if remote is None:
            record_replacement(connection, item_id, plan, "changed")
        raise ReplacementRefused("The file is still in the library. Check it in the service before trying again.")
    if not root.is_dir():
        raise ReplacementRefused("Reconnect the library folder so Mediaforce can check that the file was removed.")
    connection.execute(update(library_items).where(library_items.c.id == item_id, library_items.c.fingerprint == item["fingerprint"])
                       .values(missing_since=timestamp()))
    record_replacement(connection, item_id, plan, "deleted")


def _still_present(path: Path, *, wait_seconds: float) -> bool:
    """Whether the file is still there once the share has had up to ``wait_seconds`` to show its removal."""
    deadline = time.monotonic() + wait_seconds
    while path.exists():
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.5)
    return False
