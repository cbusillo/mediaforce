import json
from collections.abc import Collection
from typing import Any

from sqlalchemy import func, select

from mediaforce.core.db import DBClient
from mediaforce.core.db_tables import item_events, library_items
from mediaforce.library.media_scopes import scope_descendant_filter
from mediaforce.library.movie_workflow import classify_movie_path
from mediaforce.library.motion_keep_state import library_item_source_sql
from mediaforce.core.utils import timestamp

REPLACEMENT_EVENT = "original_replacement"
MOVIE_SEARCH_EVENT = "movie_search_beside"


def replacement_requests(connection: DBClient, ids: Collection[int] | None = None) -> dict[int, dict[str, Any]]:
    query = select(item_events.c.library_item_id, item_events.c.details_json, item_events.c.created_at, item_events.c.id).where(
        item_events.c.event_type == REPLACEMENT_EVENT)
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


def requested_movie_folders(connection: DBClient, titles: Collection[str]) -> set[str]:
    searches = connection.execute(select(library_items.c.rel_path, library_items.c.media_root, func.max(item_events.c.created_at))
                                  .join(item_events, item_events.c.library_item_id == library_items.c.id)
                                  .where((item_events.c.event_type == MOVIE_SEARCH_EVENT) |
                                         ((item_events.c.event_type == REPLACEMENT_EVENT) &
                                          (func.json_extract(item_events.c.details_json, "$.state") == "searched")))
                                  .group_by(library_items.c.id))
    latest: dict[str, str] = {}
    for path, root, when in searches:
        member = classify_movie_path(path, root=root)
        if member and member.title_prefix in titles:
            latest[member.title_prefix] = max(when, latest.get(member.title_prefix, ""))
    waiting = set()
    for title, when in latest.items():
        seen_since = connection.execute(select(library_items.c.rel_path, library_items.c.media_root)
                                        .where(scope_descendant_filter(library_items.c.rel_path, title), library_items.c.last_seen_at > when))
        members = (classify_movie_path(path, root=root) for path, root in seen_since)
        if not any(member and member.role == "feature" for member in members):
            waiting.add(title)
    return waiting


def replaced_sources(connection: DBClient, ids: Collection[int] | None = None) -> dict[str, str]:
    requests = replacement_requests(connection, ids)
    if not requests:
        return {}
    rows = connection.execute(select(library_items.c.id, library_items.c.rel_path, library_item_source_sql())
                              .where(library_items.c.id.in_(requests)))
    return {path: requests[item_id]["updated_at"] for item_id, path, fingerprint in rows
            if requests[item_id]["state"] in {"prepared", "deleted", "searched"} and requests[item_id]["fingerprint"] != fingerprint}


def replacement_notice_state(state: str | None, request: dict[str, Any] | None) -> str | None:
    return "prepared_extra" if state == "prepared" and request and request.get("purpose") == "remove_extra" else state


def replacements_needing_attention(connection: DBClient) -> list[dict[str, str]]:
    requests = replacement_requests(connection)
    if not requests:
        return []
    rows = connection.execute(select(library_items.c.id, library_items.c.rel_path, library_item_source_sql(),
                                     library_items.c.missing_since).where(library_items.c.id.in_(requests)))
    return [{"path": path, "state": state} for item_id, path, fingerprint, missing in rows
            if (state := replacement_notice_state(replacement_state(requests[item_id], fingerprint, missing is not None), requests[item_id]))
            in {"deleted", "prepared", "prepared_extra", "returned_damaged", "returned_extra"}]


def record_replacement(connection: DBClient, item_id: int, request: dict[str, Any], state: str) -> None:
    request = {k: v for k, v in request.items() if k not in {"updated_at", "event_id"}}
    request["state"] = state
    _record_event(connection, item_id, REPLACEMENT_EVENT, request)


def record_movie_search(connection: DBClient, item_id: int) -> None:
    _record_event(connection, item_id, MOVIE_SEARCH_EVENT, {})


def _record_event(connection: DBClient, item_id: int, event: str, request: dict[str, Any]) -> None:
    connection.execute(item_events.insert().values(library_item_id=item_id, event_type=event,
                                                  details_json=json.dumps(request), created_at=timestamp()))
    connection.commit()
