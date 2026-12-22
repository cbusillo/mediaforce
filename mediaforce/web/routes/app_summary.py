import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Callable, Collection
from contextlib import ExitStack
from contextvars import Context
from dataclasses import dataclass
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


@dataclass
class FactTopic:
    read: MainWindowRead
    inputs: Callable[[DBClient], object]
    previous: object = None
    valid_until: datetime | None = None
    reconciled_at: float = float("-inf")
    unavailable: bool = False

    def invalidate(self) -> None:
        self.valid_until = None
        self.read.invalidate()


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
        self._topics: dict[str, FactTopic] = {}
        self.add_topic("summary", payload, lambda _: external_inputs(), exclude={"library_item_evidence_state"})
        self._now = now
        self._checked_at = float("-inf")
        self.reconciled_at = float("-inf")
        self._last_clock: datetime | None = None
        self._streaming = True

    def add_topic(
        self, name: str, payload: Callable[[], dict[str, Any]], external_inputs: Callable[[DBClient], object],
        *, include: Collection[str] | None = None, exclude: Collection[str] = (),
    ) -> None:
        self.add_topics({name: payload}, external_inputs, include=include, exclude=exclude)

    def add_topics(
        self, builders: dict[str, Callable[[], dict[str, Any]]], external_inputs: Callable[[DBClient], object],
        *, include: Collection[str] | None = None, exclude: Collection[str] = (),
    ) -> None:
        def inputs(connection: DBClient) -> object:
            tokens = self._calculations.committed_inputs(connection, exclude=exclude)
            return (
                tokens if include is None else tuple((key, value) for key, value in tokens if key in include),
                external_inputs(connection),
            )

        for name, payload in builders.items():
            self._topics[name] = FactTopic(MainWindowRead(payload, keep_current=True, serialize=self._serialize), inputs)

    def _serialize(self, revision: int, facts: dict[str, Any]) -> JSONResponse:
        headers = {"Cache-Control": "no-store", "X-Mediaforce-Revision": str(revision)}
        if deadline := facts.get("valid_until"):
            headers["X-Mediaforce-Valid-Until"] = deadline
        return JSONResponse({"instance": self.instance, "revision": revision, "facts": facts}, headers=headers)

    def observe(self, *, only: str | None = None, reconcile: bool = False) -> int:
        connection = self._connection
        if connection is None:
            connection = self._observer_context.run(self._connections.enter_context, open_readonly_db(self._database))
            self._connection = connection
        now = monotonic()
        clock = self._now()
        clock_reversed = self._last_clock is not None and clock < self._last_clock
        if clock_reversed:
            self.invalidate()
        topics = self._topics.items() if only is None else [(only, self._topics[only])]
        observations: dict[Callable[[DBClient], object], object] = {}
        for name, topic in topics:
            try:
                if topic.inputs not in observations:
                    observations[topic.inputs] = topic.inputs(connection)
                inputs = observations[topic.inputs]
            except (OSError, SQLAlchemyError):
                if not topic.unavailable:
                    LOGGER.exception("Unable to observe app facts for %s", name)
                    topic.invalidate()
                topic.unavailable = True
                continue
            refresh_due = reconcile and now - topic.reconciled_at >= OBSERVATION_INTERVAL
            time_changed = topic.valid_until is not None and clock >= topic.valid_until
            if inputs != topic.previous or time_changed or topic.unavailable or refresh_due:
                topic.previous = inputs
                topic.invalidate()
                if refresh_due:
                    topic.reconciled_at = now
                    if now - self.reconciled_at >= OBSERVATION_INTERVAL:
                        self.reconciled_at = now
            topic.unavailable = False
        self._last_clock = clock
        if only is None:
            self._checked_at = now
        return self._topics[only or "summary"].read.revision

    def invalidate(self) -> None:
        for topic in self._topics.values():
            topic.invalidate()

    async def response(self, *, reconcile: bool = False, name: str = "summary") -> JSONResponse:
        topic = self._topics.get(name)
        if topic is None:
            return JSONResponse({"detail": "Unknown facts."}, status_code=404)
        try:
            revision = self.observe(only=name, reconcile=reconcile)
            if topic.unavailable:
                return JSONResponse({"detail": "Mediaforce could not observe these facts."}, status_code=500)
            response = await topic.read.response(minimum_revision=revision if reconcile else None)
            self.observe(only=name)
        except (OSError, SQLAlchemyError):
            LOGGER.exception("App facts inputs could not be read")
            return JSONResponse({"detail": "Mediaforce could not observe the library."}, status_code=500)
        if response.status_code == 200:
            deadline = response.headers.get("X-Mediaforce-Valid-Until")
            valid_until = datetime.fromisoformat(deadline) if deadline else None
            is_current = response.headers["X-Mediaforce-Revision"] == str(topic.read.revision)
            if valid_until is not None and self._now() >= valid_until:
                if is_current:
                    topic.invalidate()
                return JSONResponse({"detail": "The facts expired while being read."}, status_code=503)
            if is_current:
                topic.valid_until = valid_until
        return response

    async def changes(self) -> AsyncGenerator[str, None]:
        last_revisions: dict[str, int] = {}
        sent_at = monotonic()
        while self._streaming:
            if monotonic() - self._checked_at >= OBSERVATION_INTERVAL:
                try:
                    self.observe()
                except (OSError, SQLAlchemyError):
                    LOGGER.exception("App facts observation failed")
                    return
            revisions = {name: topic.read.revision for name, topic in self._topics.items()}
            for name, revision in revisions.items():
                if last_revisions.get(name) == revision:
                    continue
                change: dict[str, object] = {"instance": self.instance, "topic": name, "revision": revision}
                if not last_revisions:
                    change["revisions"] = revisions
                yield f"data: {json.dumps(change)}\n\n"
                sent_at = monotonic()
                if not last_revisions:
                    break
            if revisions == last_revisions and monotonic() - sent_at >= HEARTBEAT_INTERVAL:
                yield ": heartbeat\n\n"
                sent_at = monotonic()
            last_revisions = revisions
            await asyncio.sleep(OBSERVATION_INTERVAL)

    def stop_streams(self) -> None:
        self._streaming = False

    async def finish(self) -> None:
        try:
            await asyncio.gather(*(topic.read.finish() for topic in self._topics.values()))
        finally:
            self._observer_context.run(self._connections.close)


def register_app_summary_routes(app: FastAPI, summary: AppSummaryRead) -> None:
    @app.get("/api/app/summary")
    async def read_summary(reconcile: bool = False) -> JSONResponse:
        return await summary.response(reconcile=reconcile)

    @app.get("/api/app/facts/{topic}")
    async def read_facts(topic: str, reconcile: bool = False) -> JSONResponse:
        if topic == "summary":
            return JSONResponse({"detail": "Unknown facts."}, status_code=404)
        return await summary.response(name=topic, reconcile=reconcile)

    @app.get("/api/app/changes")
    async def stream_app_changes() -> StreamingResponse:
        return StreamingResponse(
            summary.changes(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
