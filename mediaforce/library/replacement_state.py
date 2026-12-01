import json
from collections.abc import Collection
from typing import Any

from sqlalchemy import select

from mediaforce.core.db import DBClient
from mediaforce.core.db_tables import item_events, library_items
from mediaforce.library.motion_keep_state import library_item_source_sql
from mediaforce.core.utils import timestamp

REPLACEMENT_EVENT = "original_replacement"
MOVIE_SEARCH_EVENT = "movie_search_beside"


def replacement_requests(connection: DBClient, ids: Collection[int] | None = None) -> dict[int, dict[str, Any]]:
    return _latest_events(connection, REPLACEMENT_EVENT, ids)


def _latest_events(connection: DBClient, event: str, ids: Collection[int] | None = None) -> dict[int, dict[str, Any]]:
    query = select(item_events.c.library_item_id, item_events.c.details_json, item_events.c.created_at, item_events.c.id).where(
        item_events.c.event_type == event)
    if ids is not None:
        if not ids:
            return {}
        query = query.where(item_events.c.library_item_id.in_(ids))
    rows = connection.execute(query.order_by(item_events.c.id))
    return {item_id: {**json.loads(details), "updated_at": when, "event_id": event_id} for item_id, details, when, event_id in rows}


def replacement_state(request: dict[str, Any] | None, fingerprint: str, missing: bool) -> str | None:
    if not request or request["fingerprint"] != fingerprint or request["state"] == "changed":
        return None
    if not missing and request["state"] in {"deleted", "searched"}:
        return "returned_extra" if request.get("purpose") == "remove_extra" else "returned_damaged"
    return request["state"]


def requested_movie_folders(connection: DBClient) -> set[str]:
    requests = replacement_requests(connection)
    beside = _latest_events(connection, MOVIE_SEARCH_EVENT)
    kept = {request["kept_path"]: request["kept_fingerprint"] for request in beside.values()}
    removed = {item_id for item_id, request in requests.items() if request.get("purpose") == "remove_extra" and request["state"] == "searched"}
    if not kept and not removed:
        return set()
    rows = connection.execute(select(library_items.c.rel_path, library_item_source_sql(), library_items.c.id, library_items.c.missing_since)
                              .where(library_items.c.rel_path.in_(kept) | library_items.c.id.in_(beside.keys() | removed)))
    return {"/".join(path.split("/")[:2]) for path, fingerprint, item_id, missing in rows
            if (missing is None and (kept.get(path) == fingerprint or
                                     (item_id in beside and fingerprint == beside[item_id]["fingerprint"])))
            or (missing is not None and item_id in removed)}


def replaced_sources(connection: DBClient, ids: Collection[int] | None = None) -> dict[str, str]:
    requests = replacement_requests(connection, ids)
    if not requests:
        return {}
    rows = connection.execute(select(library_items.c.id, library_items.c.rel_path, library_item_source_sql())
                              .where(library_items.c.id.in_(requests)))
    return {path: requests[item_id]["updated_at"] for item_id, path, fingerprint in rows
            if requests[item_id]["state"] in {"prepared", "deleted", "searched"} and requests[item_id]["fingerprint"] != fingerprint}


def replacements_needing_attention(connection: DBClient) -> list[dict[str, str]]:
    requests = replacement_requests(connection)
    if not requests:
        return []
    rows = connection.execute(select(library_items.c.id, library_items.c.rel_path, library_item_source_sql(),
                                     library_items.c.missing_since).where(library_items.c.id.in_(requests)))
    return [{"path": path, "state": "prepared_extra" if state == "prepared" and requests[item_id].get("purpose") == "remove_extra" else state}
            for item_id, path, fingerprint, missing in rows
            if (state := replacement_state(requests[item_id], fingerprint, missing is not None))
            in {"deleted", "prepared", "returned_damaged", "returned_extra"}]


def record_replacement(connection: DBClient, item_id: int, request: dict[str, Any], state: str) -> None:
    request = {k: v for k, v in request.items() if k not in {"updated_at", "event_id"}}
    request["state"] = state
    _record_event(connection, item_id, REPLACEMENT_EVENT, request)


def record_movie_search(connection: DBClient, item_id: int, fingerprint: str, kept_path: str, kept_fingerprint: str) -> None:
    _record_event(connection, item_id, MOVIE_SEARCH_EVENT, {"fingerprint": fingerprint, "kept_path": kept_path,
                                                          "kept_fingerprint": kept_fingerprint})


def _record_event(connection: DBClient, item_id: int, event: str, request: dict[str, Any]) -> None:
    connection.execute(item_events.insert().values(library_item_id=item_id, event_type=event,
                                                  details_json=json.dumps(request), created_at=timestamp()))
    connection.commit()
