"""Recorded staged-file check outcomes shared by integrity and workflow projections."""

import json
from collections.abc import Mapping
from typing import Any, Literal

from mediaforce.core.type_defs import int_value, object_dict, object_list
from mediaforce.encoding.staging import (
    FAR_BELOW_PREDICTION_CHECK, FINAL_SIZE_GOAL_CHECK, PUBLISH_COPY_UNVERIFIED, encoder_final_size_miss,
    staged_copy_requires_remake,
)

AUTOMATIC_PUBLISH_ORIGINS = frozenset({"queue", "cli-production"})
PUBLISH_ACTION_WAITS = frozenset({"approval", "copy_missing", "destination", "original_changed"})

# The automatic publisher's state for a failed copy it is making again; a new check replaces it.
REMAKING_AFTER_FAILED_CHECK = "remaking"
# The automatic publisher's state for a failed copy it could not make again, which waits on the owner.
NOT_REMADE_AFTER_FAILED_CHECK = "failed"
_NAMED_PAUSE_FIELDS = frozenset({"blockers", "error"})


def held_size_prediction(raw_validation: Any) -> dict[str, Any] | None:
    """The size comparison of a file whose only failed check is being far smaller than predicted."""
    try:
        payload = object_dict(json.loads(str(raw_validation or "{}")))
    except json.JSONDecodeError:
        return None
    size_prediction = object_dict(payload.get("size_prediction"))
    if payload.get("passed") is not False or not size_prediction.get("held"):
        return None
    failed = [
        str(object_dict(check).get("message") or "")
        for check in object_list(payload.get("checks"))
        if object_dict(check).get("passed") is False
    ]
    if failed != [FAR_BELOW_PREDICTION_CHECK]:
        return None
    return size_prediction


def awaits_check_after_final_size_miss(raw_validation: Any) -> bool:
    """The encoder kept a copy that missed its final size goal, and the file's own checks have not run yet.

    The encoder records only the size miss. The normal check still has to run before the owner can
    keep the copy or make it again, and any other failure it finds stays a failure.
    """
    try:
        payload = object_dict(json.loads(str(raw_validation or "{}")))
    except json.JSONDecodeError:
        return False
    return payload.get("passed") is False and "checks" not in payload and encoder_final_size_miss(payload) is not None


def missed_only_final_size(validation: Mapping[str, Any]) -> bool:
    """The file's checks ran and the only one it failed is its final size goal."""
    failed = [str(object_dict(check).get("message") or "") for check in object_list(validation.get("checks"))
              if object_dict(check).get("passed") is False]
    return validation.get("passed") is False and failed == [FINAL_SIZE_GOAL_CHECK]


def missed_only_over_final_size(validation: Mapping[str, Any]) -> bool:
    """The file's only failed check is its final size goal, and it came out over the most that goal allows."""
    upper_bound = int_value(object_dict(validation.get("final_size_goal")).get("upper_bound_bytes"))
    return missed_only_final_size(validation) and 0 < upper_bound < int_value(validation.get("staged_size_bytes"))


def staged_validation_outcome(raw_validation: Any) -> Literal["size_held", "failed", "remaking"] | None:
    """Whether a staged file's recorded check waits on the owner, and why; None when it does not.

    "remaking" is a failed copy Mediaforce is making again by itself, so it does not wait on the owner.
    """
    if held_size_prediction(raw_validation) is not None:
        return "size_held"
    if awaits_check_after_final_size_miss(raw_validation):
        return None
    if staged_validation_passed(raw_validation) is False:
        payload = object_dict(json.loads(str(raw_validation)))
        if object_dict(payload.get("automatic_publish")).get("state") == REMAKING_AFTER_FAILED_CHECK:
            return "remaking"
        return "failed"
    return None


def staged_validation_passed(raw_validation: Any) -> bool | None:
    if not isinstance(raw_validation, str) or not raw_validation.strip():
        return None
    try:
        payload = json.loads(raw_validation)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("passed"), bool):
        return None
    return bool(payload["passed"])


def publish_stop_awaits_owner(delivery: Mapping[str, Any]) -> bool:
    state = delivery.get("state")
    if state == "failed" and delivery.get("error") == "OperationalError" and "blockers" not in delivery:
        return False
    return state in ("unsafe", "review", PUBLISH_COPY_UNVERIFIED) or (
        state == "failed" and bool(_NAMED_PAUSE_FIELDS & delivery.keys())
    )


def stopped_publish_state(raw_validation: Any) -> str | None:
    try:
        payload = object_dict(json.loads(str(raw_validation or "{}")))
    except json.JSONDecodeError:
        return None
    delivery = object_dict(payload.get("automatic_publish"))
    if staged_copy_requires_remake(payload):
        return PUBLISH_COPY_UNVERIFIED
    needs_attention = str(delivery.get("state") or "") in PUBLISH_ACTION_WAITS
    if payload.get("passed") is not False and (needs_attention or publish_stop_awaits_owner(delivery)):
        return str(delivery["state"])
    return None


def not_remade_blockers(raw_validation: Any) -> list[str] | None:
    """Why the automatic publisher could not make a failed copy again, as codes; None when it has not given up on one.

    Only a remake that was refused records blockers; a publishing attempt that failed for another reason has none.
    """
    try:
        record = object_dict(object_dict(json.loads(str(raw_validation or "{}"))).get("automatic_publish"))
    except json.JSONDecodeError:
        return None
    if record.get("state") != NOT_REMADE_AFTER_FAILED_CHECK or "blockers" not in record:
        return None
    return [str(code) for code in object_list(record["blockers"])]
