import hashlib
import json
from pathlib import Path, PurePosixPath
from typing import Any

import av
from av.stream import Disposition
from sqlalchemy import select, update

from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient, open_db
from mediaforce.core.db_tables import library_items
from mediaforce.core.type_defs import object_dict
from mediaforce.core.utils import content_version_fingerprint, file_fingerprint, timestamp
from mediaforce.encoding.delivery_lock import delivery_lock
from mediaforce.encoding.dispatch_coordination import locked_encode_dispatch
from mediaforce.library.evidence_state import library_item_source_fingerprint
from mediaforce.library.probe import stream_duration_seconds
from mediaforce.library.replacement_service import FileService, ReplacementRefused
from mediaforce.library.replacement_state import record_replacement, replacement_requests, replacement_state
from mediaforce.library.service_keys import KeyStore, service_key
from mediaforce.library.source_evidence import pending_source_operation
from mediaforce.web.runtime.app_item import item_payload
from mediaforce.web.runtime.folder_actions import active_encode_library_item_ids


def _check_original(item: dict[str, Any], path: Path) -> None:
    stat = path.stat()
    if (file_fingerprint(path, stat, item["duration_seconds"]) != item["fingerprint"]
            or (item["content_version_fingerprint"] and content_version_fingerprint(path, stat) != item["content_version_fingerprint"])):
        raise ReplacementRefused("This file has changed. Scan the library again before replacing it.")


def _damaged_picture(path: Path, duration: float) -> bool:
    try:
        with av.open(str(path)) as container:
            video = next((stream for stream in container.streams.video if not stream.disposition & Disposition.attached_pic), None)
            if video is None:
                return False
            declared = stream_duration_seconds({
                "duration": float(video.duration * video.time_base) if video.duration and video.time_base else None,
                "tags": video.metadata,
            }) or duration
            last = 0.0
            for packet in container.demux(video):
                if packet.is_corrupt:
                    return True
                if packet.pts is not None and packet.time_base:
                    last = max(last, float((packet.pts + (packet.duration or 0) - (packet.stream.start_time or 0)) * packet.time_base))
            return 0 < last < declared - max(declared * 0.02, 2.0)
    except av.InvalidDataError:
        return True
    except av.FFmpegError:
        raise ReplacementRefused("Mediaforce couldn’t read the original to check it. Try again.") from None


def replace_original(config: MediaforceConfig, prefix: str, item_id: int, fingerprint: str, keys: KeyStore,
                     *, confirmation: str | None, search_only: bool = False) -> dict[str, Any]:
    try:
        with delivery_lock(config.paths.db_path, item_id, blocking=False) as acquired:
            if not acquired:
                raise ReplacementRefused("This file is being worked on. Try again when it finishes.")
            with open_db(config.paths.db_path) as connection:
                return _replace(connection, config, prefix, item_id, fingerprint, keys, confirmation, search_only)
    except ReplacementRefused as exc:
        return {"ok": False, "message": str(exc)}
    except (OSError, ValueError, KeyError, TypeError):
        return {"ok": False, "message": "Mediaforce couldn’t verify the file or the service’s answer. Try again."}


def _replace(connection: DBClient, config: MediaforceConfig, prefix: str, item_id: int, fingerprint: str, keys: KeyStore,
             confirmation: str | None, search_only: bool) -> dict[str, Any]:
    row = connection.execute(select(library_items).where(library_items.c.id == item_id, library_items.c.rel_path == prefix)).mappings().first()
    item = object_dict(row)
    if not item or not fingerprint or library_item_source_fingerprint(item) != fingerprint:
        raise ReplacementRefused("This file has changed. Open it again before replacing it.")
    service = {"tv": "sonarr", "movie": "radarr"}.get(config.library_type_map.get(item["media_root"], ""))
    if not service or item["media_root"] not in config.source_root_map:
        raise ReplacementRefused("Only episodes and movies in a working library can be replaced.")
    settings = object_dict(config.metadata.get(service))
    key = service_key(service, settings, keys)
    address = str(settings.get("base_url") or "")
    if not key or not address:
        raise ReplacementRefused(f"Enter the {service.title()} address and key in Settings → Connected services.")
    client = FileService(service, address, key)
    plan = replacement_requests(connection, [item_id]).get(item_id)
    state = replacement_state(plan, fingerprint, item["missing_since"] is not None)
    if search_only and state not in {"deleted", "searched"}:
        raise ReplacementRefused("This file is no longer missing. Open the item again.")
    if plan and state in {"prepared", "deleted", "searched"}:
        if state == "searched" and not search_only:
            return {"ok": True}
        if (plan["address"], plan["service"]) != (address, service):
            raise ReplacementRefused("Reconnect the server that started this replacement.")
    else:
        plan = None

    page = item_payload(config, prefix, sound=lambda _prefix: None)
    file = next((f for f in (page or {}).get("files", []) if f["library_item_id"] == item_id), {})
    if file.get("replace_fingerprint") != fingerprint:
        raise ReplacementRefused("This original is no longer waiting to be replaced.")
    path = Path(item["source_path"])
    relative = path.relative_to(config.source_root_map[item["media_root"]])
    if not plan:
        _check_original(item, path)
        plan = client.find_file(PurePosixPath(relative), item["size_bytes"])
        plan["fingerprint"] = fingerprint
    reviewed = {k: v for k, v in plan.items() if k not in {"state", "updated_at", "event_id"}}
    if search_only:
        reviewed["search_only"] = plan["event_id"]
    token = hashlib.sha256(json.dumps(reviewed, sort_keys=True).encode()).hexdigest()
    if confirmation is None:
        return {"ok": True, "confirmation": token, "target": f"{service.title()} at {address}: {plan['path']}"}
    if confirmation != token:
        raise ReplacementRefused("The server’s file changed. Open Replace again to review it.")
    if "state" not in plan:
        if not _damaged_picture(path, item["duration_seconds"] or 0):
            raise ReplacementRefused("Mediaforce couldn’t confirm damage to this original. Check it in the player.")
        record_replacement(connection, item_id, plan, "prepared")
    if state not in {"deleted", "searched"}:
        try:
            with locked_encode_dispatch(connection):
                _remove_reviewed_file(connection, client, item, path, config.source_root_map[item["media_root"]], plan)
        except BlockingIOError:
            raise ReplacementRefused("Mediaforce is starting other work. Try again in a moment.") from None
    try:
        command = client.request("POST", "command", plan["command"])
        if not isinstance(command, dict) or not command.get("id"):
            raise ReplacementRefused("The search was not confirmed.")
    except ReplacementRefused:
        raise ReplacementRefused(f"The original was removed. Choose Search again to ask {service.title()} for a new copy.") from None
    record_replacement(connection, item_id, plan, "searched")
    return {"ok": True}


def _remove_reviewed_file(connection: DBClient, client: FileService,
                         item: dict[str, Any], path: Path, root: Path, plan: dict[str, Any]) -> None:
    item_id = item["id"]
    active = active_encode_library_item_ids(connection, item["rel_path"])
    if active is None or item_id in active or pending_source_operation(connection, item_id):
        raise ReplacementRefused("This file is being worked on. Try again when it finishes.")
    resource = f"{client.file_resource}/{plan['file_id']}"
    remote = client.request("GET", resource, allow_missing=True)
    if remote is not None:
        _check_original(item, path)
        if remote["id"] != plan["file_id"] or (remote["path"], remote["size"]) != (plan["path"], plan["size"]):
            raise ReplacementRefused("The server’s file changed. Scan the library again.")
        client.request("DELETE", resource)
    try:
        path.stat()
    except FileNotFoundError:
        if not root.is_dir():
            raise ReplacementRefused("Reconnect the library folder so Mediaforce can check that the file was removed.") from None
    else:
        if remote is None:
            record_replacement(connection, item_id, plan, "changed")
        raise ReplacementRefused("The original is still in the library. Check the file in the service before trying again.")
    connection.execute(update(library_items).where(library_items.c.id == item_id, library_items.c.fingerprint == item["fingerprint"])
                       .values(missing_since=timestamp()))
    record_replacement(connection, item_id, plan, "deleted")
