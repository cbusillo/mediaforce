import json
from collections.abc import Collection
from typing import Any

from sqlalchemy import select

from mediaforce.core.db import DBClient
from mediaforce.core.db_tables import item_events
from mediaforce.core.utils import timestamp

REPLACEMENT_EVENT = "original_replacement"


def replacement_requests(connection: DBClient, ids: Collection[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    rows = connection.execute(select(item_events.c.library_item_id, item_events.c.details_json, item_events.c.created_at)
                              .where(item_events.c.library_item_id.in_(ids), item_events.c.event_type == REPLACEMENT_EVENT)
                              .order_by(item_events.c.id))
    return {item_id: {**json.loads(details), "updated_at": when} for item_id, details, when in rows}


def record_replacement(connection: DBClient, item_id: int, request: dict[str, Any], state: str) -> None:
    request["state"] = state
    connection.execute(item_events.insert().values(library_item_id=item_id, event_type=REPLACEMENT_EVENT,
                                                  details_json=json.dumps(request), created_at=timestamp()))
    connection.commit()
