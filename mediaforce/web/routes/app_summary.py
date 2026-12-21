import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import ExitStack
from contextvars import Context
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.exc import SQLAlchemyError

from mediaforce.core.db import DBClient, open_readonly_db
from mediaforce.core.utils import file_stat_signature
from mediaforce.library.calculation_reuse import LibraryCalculations
from mediaforce.web.routes.app_window import MainWindowRead

OBSERVATION_INTERVAL = 1.0
HEARTBEAT_INTERVAL = 10.0
LOGGER = logging.getLogger(__name__)


def file_inputs(path: Path) -> object:
    try:
        return file_stat_signature(path.stat())
    except FileNotFoundError:
        return None


def directory_inputs(path: Path, *suffixes: str, exclude: tuple[str, ...] = ()) -> object:
    try:
        return tuple(sorted(
            (entry.name, file_inputs(entry))
            for entry in path.iterdir() if entry.suffix in suffixes and not entry.name.endswith(exclude)
        ))
    except FileNotFoundError:
        return ()


class AppSummaryRead:
    def __init__(
        self,
        database: Path,
        calculations: LibraryCalculations,
        external_inputs: Callable[[], object],
        payload: Callable[[], dict[str, Any]],
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.instance = uuid4().hex
        self._connections = ExitStack()
        self._observer_context = Context()
        self._database = database
        self._connection: DBClient | None = None
        self._calculations = calculations
        self._external_inputs = external_inputs
        self._read = MainWindowRead(payload, keep_current=True, serialize=self._serialize)
        self._now = now
        self._inputs: object = None
        self._checked_at = float("-inf")
        self._reconciled_at = float("-inf")
        self._valid_until: datetime | None = None
        self._last_clock: datetime | None = None
        self._streaming = True

    def _serialize(self, revision: int, facts: dict[str, Any]) -> JSONResponse:
        headers = {"Cache-Control": "no-store"}
        if deadline := facts["valid_until"]:
            headers["X-Mediaforce-Valid-Until"] = deadline
        return JSONResponse({"instance": self.instance, "revision": revision, "facts": facts}, headers=headers)

    def observe(self, *, reconcile: bool = False) -> int:
        connection = self._connection
        if connection is None:
            connection = self._observer_context.run(self._connections.enter_context, open_readonly_db(self._database))
            self._connection = connection
        database = self._calculations.committed_inputs(connection, exclude={"library_item_evidence_state"})
        inputs = (database, self._external_inputs())
        now = monotonic()
        refresh_due = reconcile and now - self._reconciled_at >= OBSERVATION_INTERVAL
        clock = self._now()
        clock_reversed = self._last_clock is not None and clock < self._last_clock
        self._last_clock = clock
        time_changed = self._valid_until is not None and clock >= self._valid_until
        if inputs != self._inputs or time_changed or clock_reversed or refresh_due:
            self._inputs = inputs
            self.invalidate()
            if refresh_due:
                self._reconciled_at = now
        self._checked_at = now
        return self._read.revision

    def invalidate(self) -> None:
        self._valid_until = None
        self._read.invalidate()

    async def response(self, *, reconcile: bool = False) -> JSONResponse:
        try:
            revision = self.observe(reconcile=reconcile)
            response = await self._read.response()
            if self.observe() != revision:
                return JSONResponse({"detail": "The summary changed while being read."}, status_code=503)
        except (OSError, SQLAlchemyError):
            LOGGER.exception("App summary inputs could not be read")
            return JSONResponse({"detail": "Mediaforce could not observe the library."}, status_code=503)
        if response.status_code == 200:
            deadline = response.headers.get("X-Mediaforce-Valid-Until")
            self._valid_until = datetime.fromisoformat(deadline) if deadline else None
            if self._valid_until is not None and self._now() >= self._valid_until:
                self.observe()
                return JSONResponse({"detail": "The summary expired while being read."}, status_code=503)
        return response

    async def changes(self) -> AsyncGenerator[str, None]:
        last_revision = None
        sent_at = monotonic()
        while self._streaming:
            if monotonic() - self._checked_at >= OBSERVATION_INTERVAL:
                try:
                    self.observe()
                except (OSError, SQLAlchemyError):
                    LOGGER.exception("App summary observation failed")
                    return
            revision = self._read.revision
            if revision != last_revision:
                change: dict[str, object] = {"instance": self.instance, "topic": "summary", "revision": revision}
                if last_revision is None:
                    change["revisions"] = {"summary": revision}
                yield f"data: {json.dumps(change)}\n\n"
                last_revision, sent_at = revision, monotonic()
            elif monotonic() - sent_at >= HEARTBEAT_INTERVAL:
                yield ": heartbeat\n\n"
                sent_at = monotonic()
            await asyncio.sleep(OBSERVATION_INTERVAL)

    def stop_streams(self) -> None:
        self._streaming = False

    async def finish(self) -> None:
        try:
            await self._read.finish()
        finally:
            self._observer_context.run(self._connections.close)


def register_app_summary_routes(app: FastAPI, summary: AppSummaryRead) -> None:
    @app.get("/api/app/summary")
    async def read_summary(reconcile: bool = False) -> JSONResponse:
        return await summary.response(reconcile=reconcile)

    @app.get("/api/app/changes")
    async def stream_app_changes() -> StreamingResponse:
        return StreamingResponse(
            summary.changes(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
