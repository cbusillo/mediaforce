import asyncio
import logging
from collections.abc import Callable, Collection
from pathlib import Path
from time import monotonic
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from mediaforce.web.routes.folders import request_body
from mediaforce.web.runtime import player_stream


MAIN_WINDOW_WAIT_SECONDS = 20
COMPLETED_WINDOW_RETENTION_SECONDS = 60


class MainWindowRead:
    def __init__(self, payload: Callable[[], dict[str, Any]], *, keep_current: bool = False,
                 serialize: Callable[[int, dict[str, Any]], JSONResponse] | None = None) -> None:
        self._payload = payload
        self._keep_current = keep_current
        self._serialize = serialize
        self._generation = 0
        self._started_generation = 0
        self._pending: asyncio.Task[tuple[float, JSONResponse]] | None = None

    @property
    def revision(self) -> int:
        return self._generation

    def invalidate(self) -> None:
        self._generation += 1

    async def finish(self) -> None:
        if self._pending is not None:
            await self._pending

    def _read(self, revision: int) -> tuple[float, JSONResponse]:
        try:
            facts = self._payload()
            response = self._serialize(revision, facts) if self._serialize else JSONResponse(facts)
        except Exception:
            logging.getLogger(__name__).exception("Main-window library read failed")
            response = JSONResponse({"detail": "Mediaforce could not read the library."}, status_code=500)
        return monotonic(), response

    async def response(self) -> JSONResponse:
        generation = self._generation
        task = self._pending
        if task is not None and task.done():
            completed_at, _ = task.result()
            expired = not self._keep_current and monotonic() - completed_at > COMPLETED_WINDOW_RETENTION_SECONDS
            if self._started_generation != generation or expired:
                task = None
        if task is None:
            self._started_generation = generation
            self._pending = task = asyncio.create_task(run_in_threadpool(self._read, generation))
        if self._started_generation == generation:
            done, _ = await asyncio.wait((task,), timeout=MAIN_WINDOW_WAIT_SECONDS)
            if done and self._generation == generation:
                response = task.result()[1]
                if self._pending is task and (not self._keep_current or response.status_code != 200):
                    self._pending = None
                return response
        return JSONResponse({"detail": "Mediaforce is still reading your library."}, status_code=503)


def register_app_window_routes(
        app: FastAPI,
        *,
        main_window_payload: Callable[[], dict[str, Any]],
        tv_shows_payload: Callable[[], dict[str, Any]],
        movies_payload: Callable[[], dict[str, Any]],
        other_media_payload: Callable[[], dict[str, Any]],
        sample_payload: Callable[[str], dict[str, Any] | None],
        approve_sample_action: Callable[[str, Collection[str], str, str], dict[str, Any]],
        make_sample_action: Callable[[str, str | None, str | None, bool | None], dict[str, Any]],
        compress_season_action: Callable[[str], dict[str, Any]],
        item_payload: Callable[[str], dict[str, Any] | None] | None = None,
        player_source: Callable[[int, str], Path | None] | None = None,
        activity_payload: Callable[[], dict[str, Any]] | None = None,
        computers_payload: Callable[[], dict[str, Any]] | None = None,
        kinds_payload: Callable[[], dict[str, Any]] | None = None,
        approve_kind_action: Callable[[str, str], dict[str, Any]] | None = None,
        stop_kind_action: Callable[[str], dict[str, Any]] | None = None,
        retry_animation: Callable[[str, str], bool] | None = None,
        kind_size_action: Callable[[str, float], bool] | None = None,
        kind_sample_action: Callable[[str, str], dict[str, Any]] | None = None,
        kind_picture_action: Callable[[str, bool], dict[str, Any]] | None = None,
) -> MainWindowRead:
    window = MainWindowRead(main_window_payload)

    @app.get("/api/app/main-window")
    async def api_app_main_window() -> JSONResponse:
        return await window.response()

    if computers_payload is not None:
        read_computers = computers_payload

        @app.get("/api/app/computers")
        def api_app_computers() -> JSONResponse:
            return JSONResponse(read_computers())

    if activity_payload is not None:
        read_activity = activity_payload

        @app.get("/api/app/activity")
        def api_app_activity() -> JSONResponse:
            return JSONResponse(read_activity())

    @app.get("/api/app/tv-shows")
    def api_app_tv_shows() -> JSONResponse:
        return JSONResponse(tv_shows_payload())

    @app.get("/api/app/movies")
    def api_app_movies() -> JSONResponse:
        return JSONResponse(movies_payload())

    @app.get("/api/app/other")
    def api_app_other() -> JSONResponse:
        return JSONResponse(other_media_payload())

    if item_payload is not None:
        item_facts = item_payload

        @app.get("/api/app/items/{prefix:path}")
        def api_app_item(prefix: str) -> JSONResponse:
            facts = item_facts(prefix.strip("/"))
            return JSONResponse(facts or {}, status_code=200 if facts else 404)

    if player_source is not None:
        source_for = player_source

        @app.get("/api/app/player/{library_item_id}/{side}/{name}")
        def api_app_player(library_item_id: int, side: str, name: str) -> Response:
            source = source_for(library_item_id, side)
            if source is None:
                return JSONResponse({}, status_code=404)
            try:
                served = player_stream.serve(source, name)
            except player_stream.SegmentNotFound:
                return JSONResponse({}, status_code=404)
            return Response(served.body, media_type=served.media_type)

    if kinds_payload is not None and approve_kind_action is not None and stop_kind_action is not None:
        kinds_facts, approve_kind, stop_kind = kinds_payload, approve_kind_action, stop_kind_action

        @app.get("/api/app/kinds")
        def api_app_kinds() -> JSONResponse:
            return JSONResponse(kinds_facts())

        @app.post("/api/app/kinds/{kind}/approve")
        async def api_app_kind_approve(kind: str, request: Request) -> JSONResponse:
            body = await request_body(request)
            result = await run_in_threadpool(approve_kind, kind, str(body.get("from_prefix") or "").strip("/"))
            return JSONResponse(result, status_code=200 if result.get("ok") else 409)

        @app.post("/api/app/kinds/{kind}/stop")
        def api_app_kind_stop(kind: str) -> JSONResponse:
            return JSONResponse(stop_kind(kind))

    if retry_animation is not None:
        retry = retry_animation

        @app.post("/api/app/kinds/cartoon/retry")
        async def api_app_retry_animation(request: Request) -> JSONResponse:
            body = await request_body(request)
            ok = await run_in_threadpool(retry, str(body.get("prefix") or ""), str(body.get("source") or ""))
            return JSONResponse({"ok": ok}, status_code=200 if ok else 409)

    if kind_size_action is not None:
        choose_size = kind_size_action

        @app.post("/api/app/kinds/{kind}/size")
        async def api_app_kind_size(kind: str, request: Request) -> JSONResponse:
            size = (await request_body(request)).get("size_mb")
            ok = isinstance(size, (int, float)) and await run_in_threadpool(choose_size, kind, size)
            return JSONResponse({"ok": ok}, status_code=200 if ok else 409)

    if kind_sample_action is not None:
        make_group_sample = kind_sample_action

        @app.post("/api/app/kinds/{kind}/sample")
        async def api_app_kind_sample(kind: str, request: Request) -> JSONResponse:
            prefix = str((await request_body(request)).get("prefix") or "")
            result = await run_in_threadpool(make_group_sample, kind, prefix)
            return JSONResponse(result, status_code=200 if result.get("ok") else 409)

    if kind_picture_action is not None:
        choose_picture = kind_picture_action

        @app.post("/api/app/kinds/{kind}/picture")
        async def api_app_kind_picture(kind: str, request: Request) -> JSONResponse:
            keep = (await request_body(request)).get("keep_full_height")
            if not isinstance(keep, bool):
                return JSONResponse({"ok": False, "code": "refused"}, status_code=400)
            result = await run_in_threadpool(choose_picture, kind, keep)
            return JSONResponse(result, status_code=200 if result.get("ok") else 409)

    @app.get("/api/app/samples/{prefix:path}")
    def api_app_sample(prefix: str) -> JSONResponse:
        facts = sample_payload(prefix.strip("/"))
        return JSONResponse(facts or {}, status_code=200 if facts else 404)

    @app.post("/api/app/samples/{prefix:path}/approve")
    async def api_app_sample_approve(prefix: str, request: Request) -> JSONResponse:
        body = await request_body(request)
        confirm = body.get("confirm")
        result = await run_in_threadpool(
            approve_sample_action,
            prefix.strip("/"),
            {value for value in confirm if isinstance(value, str)} if isinstance(confirm, list) else set(),
            str(body.get("reviewed_draft_hash") or ""),
            str(body.get("approval_scope") or "season"),
        )
        return JSONResponse(result, status_code=200 if result.get("ok") else 409)

    @app.post("/api/app/samples/{prefix:path}/compress")
    async def api_app_sample_compress(prefix: str) -> JSONResponse:
        result = await run_in_threadpool(compress_season_action, prefix.strip("/"))
        return JSONResponse(result, status_code=200 if result.get("ok") else 409)

    @app.post("/api/app/samples/{prefix:path}/make")
    async def api_app_sample_make(prefix: str, request: Request) -> JSONResponse:
        body = await request_body(request)
        size = body.get("size")
        balance = body.get("balance")
        keep_full_height = body.get("keep_full_height")
        result = await run_in_threadpool(
            make_sample_action, prefix.strip("/"), size if isinstance(size, str) else None,
            balance if isinstance(balance, str) else None, keep_full_height if isinstance(keep_full_height, bool) else None,
        )
        return JSONResponse(result, status_code=200 if result.get("ok") else 409)

    return window
