from typing import Any


from mediaforce.web.runtime.app_window import catalog_title_facts


def _unit(prefix: str, *, readiness: str = "ready", lane: str | None = "encode", size: int = 1000,
          reclaim: int | None = 600, loading: bool = False, **extra: Any) -> dict[str, Any]:
    return {
        "prefix": prefix,
        "title": prefix.split("/")[-1],
        "library_label": "Home videos",
        "item_count": 3,
        "total_size_bytes": size,
        "projected_reclaim_bytes": reclaim,
        "details_loading": loading,
        "profile_readiness": {"state": readiness},
        "page_state": {"key": "ready_to_make", "needs_you": False},
        "workflow_state": {"primary_lane": lane},
    } | extra


def test_other_media_list_biggest_first_with_their_estimates() -> None:
    payload = catalog_title_facts((
        _unit("other/Trips", size=3000, reclaim=2000),
        _unit("other/Wedding.mkv", size=9000, reclaim=None),
        _unit("other/Recitals", size=500, loading=True),
        {"prefix": ""},
    ))

    items = payload["items"]
    assert [item["prefix"] for item in items] == ["other/Wedding.mkv", "other/Trips", "other/Recitals"]
    assert [item["estimated_saved_bytes"] for item in items] == [None, 2000, None]
    assert payload["truncated"] is False


def test_a_capped_library_says_so() -> None:
    assert catalog_title_facts((_unit("other/a"),), truncated=True)["truncated"] is True


def test_other_media_with_unestimated_files_has_no_complete_estimate() -> None:
    payload = catalog_title_facts((_unit("other/Trips", estimate_unavailable_count=1),))
    assert payload["items"][0]["estimated_saved_bytes"] is None


def test_finished_other_files_need_no_estimate_but_incomplete_membership_stays_unknown() -> None:
    finished = _unit("other/Trips", lane=None, reclaim=None, statuses={"promoted": 3})
    assert catalog_title_facts((finished,))["items"][0]["estimated_saved_bytes"] == 0
    capped = finished | {"statuses": {"promoted": 2}}
    assert catalog_title_facts((capped,))["items"][0]["estimated_saved_bytes"] is None
