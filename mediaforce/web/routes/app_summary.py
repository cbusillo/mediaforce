import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Callable, Collection
from contextlib import ExitStack
from contextvars import Context, ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, monotonic_ns
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from mediaforce.core.db import DBClient, open_readonly_db
from mediaforce.core.media_storage import MediaPathProbe, probe_media_path
from mediaforce.core.utils import file_stat_signature
from mediaforce.library.calculation_reuse import LibraryCalculations

FACT_WAIT_SECONDS = 20
OBSERVATION_INTERVAL = 1.0
HEARTBEAT_INTERVAL = 10.0
DETAIL_RETENTION = 720.0
DETAIL_PROBE_INTERVAL = 5.0
LOGGER = logging.getLogger(__name__)
FactPayload = dict[str, Any] | None

_watched_files: ContextVar[dict[Path, object] | None] = ContextVar("detail_files", default=None)


def probe_detail_file(path: Path) -> MediaPathProbe:
    probe = probe_media_path(path)
    files = _watched_files.get()
    if files is not None:
        files.setdefault(path, _probe_inputs(probe))
    return probe


def watch_detail_file(path: Path) -> None:
    if _watched_files.get() is not None:
        probe_detail_file(path)


def file_inputs(path: Path) -> object:
    try:
        return file_stat_signature(path.stat())
    except FileNotFoundError:
        return None


def _probe_inputs(probe: MediaPathProbe) -> object:
    return file_stat_signature(probe.info) if probe.info is not None else probe.problem


def _probe_detail_paths(paths: Collection[Path]) -> dict[Path, object]:
    return {path: _probe_inputs(probe_media_path(path)) for path in paths}


def directory_inputs(path: Path, *suffixes: str, exclude: tuple[str, ...] = ()) -> object:
    try:
        return tuple(sorted(
            (entry.name, file_inputs(entry))
            for entry in path.iterdir() if entry.suffix in suffixes and not entry.name.endswith(exclude)
        ))
    except FileNotFoundError:
        return ()


class FactRead:
    def __init__(self, payload: Callable[[], FactPayload],
                 serialize: Callable[[int, FactPayload], JSONResponse], *, detail: bool = False) -> None:
        self._payload = payload
        self._serialize = serialize
        self._generation = monotonic_ns() if detail else 0
        self._detail = detail
        self._started_generation = 0
        self._pending: asyncio.Task[JSONResponse] | None = None
        self.files: dict[Path, object] = {}

    @property
    def revision(self) -> int:
        return self._generation

    def invalidate(self) -> None:
        self._generation += 1

    async def finish(self) -> None:
        if self._pending is not None:
            await asyncio.wait((self._pending,))

    def _read(self, revision: int) -> JSONResponse:
        if not self._detail:
            return self._serialize(revision, self._payload())
        files: dict[Path, object] = {}
        token = _watched_files.set(files)
        try:
            return self._serialize(revision, self._payload())
        finally:
            _watched_files.reset(token)
            self.files = files

    @staticmethod
    def _log_failure(task: asyncio.Task[JSONResponse]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            LOGGER.error("App facts read failed", exc_info=error)

    async def response(self, *, minimum_revision: int | None = None) -> JSONResponse:
        wait_until = monotonic() + FACT_WAIT_SECONDS
        for _ in range(2):
            generation = self._generation
            task = self._pending
            if task is not None and task.done() and self._started_generation != generation:
                task = None
            if task is None:
                self._started_generation = generation
                self._pending = task = asyncio.create_task(run_in_threadpool(self._read, generation))
                task.add_done_callback(self._log_failure)
            started_generation = self._started_generation
            done, _ = await asyncio.wait((task,), timeout=max(0, wait_until - monotonic()))
            if not done:
                break
            if minimum_revision is not None and started_generation < minimum_revision:
                continue
            if task.exception() is None:
                return task.result()
            if self._pending is task:
                self._pending = None
            return JSONResponse({"detail": "Mediaforce could not read the library."}, status_code=500)
        return JSONResponse({"detail": "Mediaforce is still reading your library."}, status_code=503)


@dataclass
class FactTopic:
    read: FactRead
    inputs: tuple[Callable[[DBClient], object], ...]
    previous: object = None
    valid_until: datetime | None = None
    reconciled_at: float = float("-inf")
    unavailable: bool = False
    retained_until: float | None = None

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
        self._detail_probe: asyncio.Task[None] | None = None
        self._detail_probed_at = float("-inf")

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
            self._topics[name] = FactTopic(FactRead(payload, self._serialize), (inputs,))

    def retain_detail(
        self, name: str, payload: Callable[[], FactPayload], *inputs: Callable[[DBClient], object],
    ) -> None:
        if name not in self._topics:
            self._topics[name] = FactTopic(FactRead(payload, self._serialize, detail=True), inputs)
        self._topics[name].retained_until = monotonic() + DETAIL_RETENTION

    def _serialize(self, revision: int, facts: FactPayload) -> JSONResponse:
        if facts is None:
            return JSONResponse({}, status_code=404, headers={"Cache-Control": "no-store"})
        headers = {
            "Cache-Control": "no-store",
            "X-Mediaforce-Revision": str(revision),
            "X-Mediaforce-Built-At": datetime.now(UTC).isoformat(),
        }
        if isinstance(deadline := facts.get("valid_until"), str):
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
        if only is None:
            for name, topic in list(self._topics.items()):
                if topic.retained_until is not None and now >= topic.retained_until:
                    del self._topics[name]
        topics = self._topics.items() if only is None else [(only, self._topics[only])]
        observations: dict[Callable[[DBClient], object], object] = {}
        for name, topic in topics:
            try:
                for source in topic.inputs:
                    if source not in observations:
                        observations[source] = source(connection)
                inputs = tuple(observations[source] for source in topic.inputs)
            except (OSError, SQLAlchemyError, ValueError):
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

    def invalidate(self, *, include_details: bool = True) -> None:
        for topic in self._topics.values():
            if include_details or topic.retained_until is None:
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

    async def _probe_details(self, watched: dict[str, dict[Path, object]]) -> None:
        current = await run_in_threadpool(_probe_detail_paths, {path for files in watched.values() for path in files})
        for name, previous in watched.items():
            topic = self._topics.get(name)
            if topic is not None and topic.read.files is previous:
                observed = {path: current[path] for path in previous}
                if observed != previous:
                    topic.read.files = observed
                    topic.invalidate()

    def _check_detail_paths(self) -> None:
        now = monotonic()
        if now - self._detail_probed_at < DETAIL_PROBE_INTERVAL:
            return
        if self._detail_probe is not None and not self._detail_probe.done():
            return
        self._detail_probed_at = now
        watched = {name: topic.read.files for name, topic in self._topics.items() if topic.read.files}
        if watched:
            self._detail_probe = asyncio.create_task(self._probe_details(watched))

    async def changes(self) -> AsyncGenerator[str, None]:
        last_revisions: dict[str, int] = {}
        sent_at = monotonic()
        while self._streaming:
            if monotonic() - self._checked_at >= OBSERVATION_INTERVAL:
                try:
                    self.observe()
                    self._check_detail_paths()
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
        if self._detail_probe is not None:
            self._detail_probe.cancel()
            await asyncio.gather(self._detail_probe, return_exceptions=True)
        try:
            await asyncio.gather(*(topic.read.finish() for topic in self._topics.values()))
        finally:
            self._observer_context.run(self._connections.close)


def register_app_summary_routes(
    app: FastAPI, summary: AppSummaryRead, *, retain_detail: Callable[[str, str], bool] = lambda *_: False,
) -> None:
    @app.get("/api/app/summary")
    async def read_summary(reconcile: bool = False) -> JSONResponse:
        return await summary.response(reconcile=reconcile)

    @app.get("/api/app/facts/{topic}")
    async def read_facts(topic: str, reconcile: bool = False) -> JSONResponse:
        if topic == "summary":
            return JSONResponse({"detail": "Unknown facts."}, status_code=404)
        return await summary.response(name=topic, reconcile=reconcile)

    @app.api_route("/api/app/facts/{kind}/{prefix:path}", methods=["GET", "HEAD"])
    async def read_detail(kind: str, prefix: str, request: Request, reconcile: bool = False) -> Response:
        prefix = prefix.strip("/")
        if not retain_detail(kind, prefix):
            return JSONResponse({"detail": "Unknown facts."}, status_code=404)
        if request.method == "HEAD":
            return Response(status_code=204)
        return await summary.response(name=f"{kind}/{prefix}", reconcile=reconcile)

    @app.get("/api/app/changes")
    async def stream_app_changes() -> StreamingResponse:
        return StreamingResponse(
            summary.changes(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
