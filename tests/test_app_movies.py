from typing import Any


from mediaforce.web.runtime.app_window import catalog_title_facts


def _title(prefix: str, *, lane: str | None = "encode", state: str | None = "encode_candidates", size: int = 1000,
           reclaim: int | None = 600, loading: bool = False, **extra: Any) -> dict[str, Any]:
    return {
        "prefix": prefix,
        "title": prefix.split("/")[-1],
        "library_label": "Movies",
        "availability": "production",
        "item_count": 2,
        "total_size_bytes": size,
        "projected_reclaim_bytes": reclaim,
        "details_loading": loading,
        "page_state": {"key": "ready_to_make", "needs_you": False},
        "workflow_state": {"state": state, "primary_lane": lane},
        "review_badge": {"label": None, "tone": None, "detail": None},
        "promotion_conflicts": [],
    } | extra


def test_movies_list_biggest_first_with_their_estimates() -> None:
    movies = catalog_title_facts([
        _title("movies/Alien (1979)", size=3000, reclaim=2000),
        _title("movies/Heat (1995)", size=9000, reclaim=None),
        _title("movies/Up (2009)", size=500, loading=True),
        {"prefix": ""},
    ])["items"]

    assert [movie["prefix"] for movie in movies] == ["movies/Heat (1995)", "movies/Alien (1979)", "movies/Up (2009)"]
    assert [movie["estimated_saved_bytes"] for movie in movies] == [None, 2000, None]


def test_a_finished_movie_has_no_remaining_savings_to_estimate() -> None:
    title = _title("movies/Alien (1979)", state="complete", lane="complete", reclaim=None)
    assert catalog_title_facts([title])["items"][0]["estimated_saved_bytes"] == 0
    assert catalog_title_facts([title | {"details_loading": True}])["items"][0]["estimated_saved_bytes"] is None
