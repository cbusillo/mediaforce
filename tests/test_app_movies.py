import json
from typing import Any

from fastapi import FastAPI
from starlette.routing import Route

from mediaforce.web.routes.app_window import register_app_window_routes
from mediaforce.web.runtime.app_window import movies_payload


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
    movies = movies_payload([
        _title("movies/Alien (1979)", size=3000, reclaim=2000),
        _title("movies/Heat (1995)", size=9000, reclaim=None),
        _title("movies/Up (2009)", size=500, loading=True),
        {"prefix": ""},
    ])["movies"]

    assert [movie["prefix"] for movie in movies] == ["movies/Heat (1995)", "movies/Alien (1979)", "movies/Up (2009)"]
    assert movies[1] == {
        "prefix": "movies/Alien (1979)", "title": "Alien (1979)", "library": "Movies", "file_count": 2,
        "bytes": 3000, "estimated_saved_bytes": 2000, "state": "ready", "needs_you": False, "page_state": {"key": "ready_to_make", "needs_you": False},
    }
    assert [movie["estimated_saved_bytes"] for movie in movies] == [None, 2000, None]


def test_a_finished_movie_has_no_remaining_savings_to_estimate() -> None:
    title = _title("movies/Alien (1979)", state="complete", lane="complete", reclaim=None)
    assert movies_payload([title])["movies"][0]["estimated_saved_bytes"] == 0
    assert movies_payload([title | {"details_loading": True}])["movies"][0]["estimated_saved_bytes"] is None


def test_the_route_serves_the_movies() -> None:
    app = FastAPI()
    register_app_window_routes(
        app, main_window_payload=dict, tv_shows_payload=dict,
        movies_payload=lambda: movies_payload([_title("movies/Heat (1995)")]), other_media_payload=dict,
        sample_payload=lambda _prefix: None, approve_sample_action=lambda *_args: {}, make_sample_action=lambda *_args: {},
        compress_season_action=lambda _prefix: {},
    )
    endpoint = next(route.endpoint for route in app.routes if isinstance(route, Route) and route.path == "/api/app/movies")
    response = endpoint()
    assert [movie["prefix"] for movie in json.loads(response.body)["movies"]] == ["movies/Heat (1995)"]
