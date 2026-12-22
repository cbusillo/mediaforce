import json
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import ANY, Mock, patch

from sqlalchemy import select, update

from mediaforce.cli import _schedule_aware_evidence_host_rows, main as cli_main
from mediaforce.core.config import ConfigPaths, MediaforceConfig
from mediaforce.core.db import open_db, reset_engine_cache
from mediaforce.core.db_tables import library_item_evidence_state, library_items
from mediaforce.core.utils import content_version_fingerprint, file_fingerprint
from mediaforce.encoding.cadence import CADENCE_EVIDENCE_KIND, analyze_cadence, reclassify_cadence_summary, \
    unavailable_cadence_summary
from mediaforce.encoding.fingerprint import MEDIA_FINGERPRINT_EVIDENCE_KIND, analyze_media_fingerprint
from mediaforce.library.background_work import set_background_work_paused
from mediaforce.library.evidence_queue import EVIDENCE_WORK_PRIORITY_REPRESENTATIVE, MAX_CONCURRENT_EVIDENCE_FILES, EvidenceWorkClaim, cancel_evidence_queue, claim_next_evidence_work, \
    evidence_queue_summary, extend_evidence_claim, mark_evidence_attempt_started, pause_evidence_queue, recover_evidence_queue, \
    original_intake_hold, queue_decision_evidence_work, resume_evidence_queue, start_evidence_work, transition_evidence_work
from mediaforce.library.evidence_state import EVIDENCE_STATE_CLASSIFICATION_REQUIRED, EVIDENCE_STATE_CURRENT, \
    load_library_item_evidence_states, rebuild_library_item_evidence_states, sync_library_item_evidence_state
from mediaforce.library.evidence_worker import EVIDENCE_JOB_HEARTBEAT_SECONDS, EVIDENCE_JOB_LEASE_SECONDS, \
    EvidenceWorkerDeps, process_evidence_queue_once, run_evidence_queue_until_blocked
from mediaforce.library.source_prefetch import StopSignal
from mediaforce.web.runtime.app_window import app_window_payload
from mediaforce.library.decision_evidence import cadence_evidence_blocker, cadence_queue_partition, \
    cadence_safety_partition
from mediaforce.ops.operator_work import start_ready_evidence_work
from mediaforce.encoding.queue_actions import resume_encode_queue_action


class EvidenceWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project_root = Path(self.temp_dir.name)
        self.media_root = self.project_root / "tv"
        self.media_root.mkdir()
        self.config = MediaforceConfig(
            raw={
                "media": {
                    "libraries": [
                        {
                            "key": "tv",
                            "path": str(self.media_root),
                            "type": "tv",
                            "availability": "production",
                        }
                    ]
                }
            },
            paths=ConfigPaths(
                project_root=self.project_root,
                config_path=self.project_root / "config.toml",
                db_path=self.project_root / "state" / "library.sqlite3",
                run_manifest_dir=self.project_root / "state" / "runs",
                web_state_dir=self.project_root / "state" / "web",
                review_dir=self.project_root / "state" / "review",
                runtime_settings_path=self.project_root / "state" / "settings.json",
                runtime_reservation_dir=(
                    self.project_root / "runtime-reservations"
                ),
            ),
        )

    def tearDown(self) -> None:
        reset_engine_cache()
        self.temp_dir.cleanup()

    def test_explicit_scope_queues_only_noncurrent_independent_kinds(self) -> None:
        item_id, _path = self._insert_item(
            1,
            cadence_summary_json=self._cadence_summary_json(),
            media_fingerprint_json=None,
        )

        with open_db(self.config.paths.db_path) as connection:
            summary = start_evidence_work(connection, self.config, "tv/show/item-1.mkv")
            rows = connection.execute(
                select(
                    library_item_evidence_state.c.evidence_kind,
                    library_item_evidence_state.c.work_status,
                ).where(library_item_evidence_state.c.library_item_id == item_id)
            ).mappings().fetchall()

        self.assertEqual(summary["item_count"], 1)
        self.assertEqual(summary["status"], "paused")
        self.assertTrue(summary["is_paused"])
        self.assertEqual(summary["scope"]["work_limit"], 25)
        self.assertEqual(
            [(row["evidence_kind"], row["work_status"]) for row in rows],
            [(CADENCE_EVIDENCE_KIND, None), (MEDIA_FINGERPRINT_EVIDENCE_KIND, "queued")],
        )

    def test_claim_is_single_concurrency_and_pause_prevents_new_claim(self) -> None:
        self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as connection:
            start_evidence_work(connection, self.config, "tv")
            pause_evidence_queue(connection)
        with open_db(self.config.paths.db_path) as connection:
            paused_claim = claim_next_evidence_work(connection, worker_id="worker-a", lease_seconds=30)
            resume_evidence_queue(connection)
        with open_db(self.config.paths.db_path) as connection:
            first_claim = claim_next_evidence_work(connection, worker_id="worker-a", lease_seconds=30)
        with open_db(self.config.paths.db_path) as connection:
            second_claim = claim_next_evidence_work(connection, worker_id="worker-b", lease_seconds=30)

        self.assertIsNone(paused_claim)
        self.assertIsNotNone(first_claim)
        self.assertIsNone(second_claim)

    def test_automatic_runner_measures_distinct_files_concurrently(self) -> None:
        from mediaforce.ops.operator_work import BoundedEvidenceRunner

        item_ids = {self._insert_item(index, cadence_summary_json=None, media_fingerprint_json=None)[0]
                    for index in range(1, MAX_CONCURRENT_EVIDENCE_FILES + 1)}
        self._queue_unpaused_analysis(item_ids)
        started = threading.Event()
        release = threading.Event()
        paths: set[Path] = set()
        lock = threading.Lock()

        def analyze(path: Path, kind: str, **_kwargs: object) -> dict[str, object]:
            with lock:
                paths.add(path)
                if len(paths) == len(item_ids):
                    started.set()
            if not release.wait(10):
                raise RuntimeError("The test did not release concurrent analysis")
            return json.loads(self._cadence_summary_json() if kind == CADENCE_EVIDENCE_KIND else self._fingerprint_summary_json())

        deps = replace(self._deps(analyze), lease_seconds=EVIDENCE_JOB_LEASE_SECONDS,
                       heartbeat_seconds=EVIDENCE_JOB_HEARTBEAT_SECONDS)
        runner = BoundedEvidenceRunner(self.config.paths.config_path, deps=deps)
        with patch("mediaforce.library.evidence_worker.discover_originals", return_value=0):
            runner.start(max_work_items=None)
            try:
                self.assertTrue(started.wait(5), "Every file should start before any analyzer is released")
                with open_db(self.config.paths.db_path) as connection:
                    running = connection.execute(select(library_item_evidence_state).where(
                        library_item_evidence_state.c.work_status == "running")).mappings().all()
                self.assertEqual({row["library_item_id"] for row in running}, item_ids)
                self.assertEqual({(row["library_item_id"], row["evidence_kind"]) for row in running},
                    {(item_id, kind) for item_id in item_ids for kind in (CADENCE_EVIDENCE_KIND, MEDIA_FINGERPRINT_EVIDENCE_KIND)})
            finally:
                release.set()
                runner.join()
        with open_db(self.config.paths.db_path) as connection:
            statuses = connection.execute(select(library_item_evidence_state.c.work_status)).scalars().all()
        self.assertEqual(set(statuses), {"completed"})

    def test_parallel_admission_counts_files_and_keeps_a_slot_until_both_rows_finish(self) -> None:
        item_ids = [self._insert_item(index, cadence_summary_json=None, media_fingerprint_json=None)[0]
                    for index in range(1, MAX_CONCURRENT_EVIDENCE_FILES + 2)]
        self._queue_unpaused_analysis(item_ids)
        pairs = []
        for index in range(MAX_CONCURRENT_EVIDENCE_FILES):
            with open_db(self.config.paths.db_path) as connection:
                primary = claim_next_evidence_work(connection, worker_id=f"worker-{index}", lease_seconds=30,
                    max_running_files=MAX_CONCURRENT_EVIDENCE_FILES)
            assert primary is not None
            with open_db(self.config.paths.db_path) as connection:
                companion = extend_evidence_claim(connection, primary, lease_seconds=30)
            assert companion is not None
            pairs.append((primary, companion))
        self.assertEqual({primary.library_item_id for primary, _companion in pairs}, set(item_ids[:-1]))
        with open_db(self.config.paths.db_path) as connection:
            self.assertIsNone(claim_next_evidence_work(connection, worker_id="extra", lease_seconds=30,
                max_running_files=MAX_CONCURRENT_EVIDENCE_FILES))
            transition_evidence_work(connection, pairs[0][0], work_status="completed")
        with open_db(self.config.paths.db_path) as connection:
            self.assertIsNone(claim_next_evidence_work(connection, worker_id="extra", lease_seconds=30,
                max_running_files=MAX_CONCURRENT_EVIDENCE_FILES))
            transition_evidence_work(connection, pairs[0][1], work_status="completed")
        with open_db(self.config.paths.db_path) as connection:
            next_claim = claim_next_evidence_work(connection, worker_id="extra", lease_seconds=30,
                max_running_files=MAX_CONCURRENT_EVIDENCE_FILES)
        assert next_claim is not None
        self.assertEqual(next_claim.library_item_id, item_ids[-1])

    def test_parallel_shutdown_during_host_check_prevents_claims(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        self._queue_unpaused_analysis([item_id])
        self.config.raw["remote_hosts"] = [{"host": "fixture.example", "mode": "ssh",
                                            "source_roots": {"tv": str(self.media_root)}}]
        stop = threading.Event()

        def hosts(_config: MediaforceConfig) -> list[dict[str, object]]:
            stop.set()
            return [{"key": "fixture.example", "available": True, "capabilities": ["encode_queue"]}]

        deps = replace(self._deps(Mock()), evidence_host_rows=hosts)
        with patch("mediaforce.library.evidence_worker.process_evidence_queue_once") as process:
            result = run_evidence_queue_until_blocked(config_path=self.config.paths.config_path, config=self.config,
                deps=deps, max_work_items=None, max_running_files=MAX_CONCURRENT_EVIDENCE_FILES, stop_event=stop)
        process.assert_not_called()
        self.assertEqual(result["processed_count"], 0)
        self.assertEqual(result["stop_reason"], "shutdown")

    def test_independent_callers_share_the_same_file_admission_bound(self) -> None:
        item_ids = [self._insert_item(index, cadence_summary_json=None, media_fingerprint_json=None)[0]
                    for index in range(1, MAX_CONCURRENT_EVIDENCE_FILES + 2)]
        self._queue_unpaused_analysis(item_ids)
        ready = threading.Barrier(len(item_ids))

        def claim(index: int) -> EvidenceWorkClaim | None:
            ready.wait(timeout=5)
            with open_db(self.config.paths.db_path) as connection:
                return claim_next_evidence_work(connection, worker_id=f"caller-{index}", lease_seconds=30,
                    max_running_files=MAX_CONCURRENT_EVIDENCE_FILES)

        with ThreadPoolExecutor(max_workers=len(item_ids)) as executor:
            claims = list(executor.map(claim, range(len(item_ids))))
        admitted = [row for row in claims if row is not None]
        self.assertEqual(len(admitted), MAX_CONCURRENT_EVIDENCE_FILES)
        self.assertEqual(len({row.library_item_id for row in admitted}), len(admitted))

    def test_parallel_worker_failure_stops_owned_peers_without_setting_the_app_stop(self) -> None:
        app_stop = threading.Event()
        entered = threading.Barrier(MAX_CONCURRENT_EVIDENCE_FILES)
        lock = threading.Lock()
        calls = 0
        peer_stops: list[bool] = []

        def unit(**kwargs: object) -> dict[str, object]:
            nonlocal calls
            with lock:
                index = calls
                calls += 1
            entered.wait(timeout=3)
            if index == 0:
                raise RuntimeError("worker cleanup failed")
            stop = cast(StopSignal, kwargs["stop_event"])
            deadline = time.monotonic() + 3
            while not stop.is_set() and time.monotonic() < deadline:
                threading.Event().wait(0.01)
            with lock:
                peer_stops.append(stop.is_set())
            return {"processed_count": 0}

        with patch("mediaforce.library.evidence_worker._run_evidence_queue_unit", side_effect=unit):
            with self.assertRaises(RuntimeError):
                run_evidence_queue_until_blocked(config_path=self.config.paths.config_path, config=self.config,
                    deps=self._deps(Mock()), max_work_items=None, max_running_files=MAX_CONCURRENT_EVIDENCE_FILES,
                    stop_event=app_stop)
        self.assertFalse(app_stop.is_set())
        self.assertEqual(peer_stops, [True] * (MAX_CONCURRENT_EVIDENCE_FILES - 1))

    def test_parallel_runner_refills_workers_after_new_work_arrives(self) -> None:
        items = [self._insert_item(index, cadence_summary_json=None, media_fingerprint_json=None)
                 for index in range(1, MAX_CONCURRENT_EVIDENCE_FILES + 2)]
        item_ids = [item_id for item_id, _path in items]
        self._queue_unpaused_analysis(item_ids[:1])
        empty_workers = threading.Event()
        later_started = threading.Event()
        first_refilled = threading.Event()
        late_empty = threading.Event()
        release_empty = threading.Event()
        release = threading.Event()
        lock = threading.Lock()
        added = False
        paths: set[Path] = set()
        empty_calls = 0
        actual_process = process_evidence_queue_once

        def process(**kwargs: Any) -> int:
            nonlocal empty_calls
            count = actual_process(**kwargs)
            if not count:
                with lock:
                    empty_calls += 1
                    index = empty_calls
                    if empty_calls >= MAX_CONCURRENT_EVIDENCE_FILES - 1:
                        empty_workers.set()
                if index == 1:
                    late_empty.set()
                    if not release_empty.wait(10):
                        raise RuntimeError("The test did not release the late empty claim")
            return count

        def analyze(path: Path, kind: str, **_kwargs: object) -> dict[str, object]:
            nonlocal added
            if path == items[0][1]:
                if not empty_workers.wait(3):
                    raise RuntimeError("Other workers did not reach the empty queue")
                if not added:
                    added = True
                    self._queue_unpaused_analysis(item_ids[1:])
            else:
                with lock:
                    paths.add(path)
                    if len(paths) >= MAX_CONCURRENT_EVIDENCE_FILES - 1:
                        first_refilled.set()
                    if len(paths) == len(item_ids) - 1:
                        later_started.set()
                if not release.wait(10):
                    raise RuntimeError("The test did not release later analysis")
            return json.loads(self._cadence_summary_json() if kind == CADENCE_EVIDENCE_KIND else self._fingerprint_summary_json())

        from mediaforce.ops.operator_work import BoundedEvidenceRunner
        deps = replace(self._deps(analyze), lease_seconds=EVIDENCE_JOB_LEASE_SECONDS,
                       heartbeat_seconds=EVIDENCE_JOB_HEARTBEAT_SECONDS)
        runner = BoundedEvidenceRunner(self.config.paths.config_path, deps=deps)
        with patch("mediaforce.library.evidence_worker.process_evidence_queue_once", side_effect=process), patch(
            "mediaforce.library.evidence_worker.discover_originals", return_value=0
        ):
            runner.start(max_work_items=None)
            try:
                self.assertTrue(late_empty.wait(3))
                self.assertTrue(first_refilled.wait(4), "Progress must wake an already idle file slot")
                release_empty.set()
                self.assertTrue(later_started.wait(3), "A late empty claim must also return its slot after progress")
            finally:
                release_empty.set()
                release.set()
                runner.join()
        with open_db(self.config.paths.db_path) as connection:
            statuses = connection.execute(select(library_item_evidence_state.c.work_status)).scalars().all()
        self.assertEqual(set(statuses), {"completed"})

    def test_parallel_priority_hold_elects_one_file_only_when_capacity_is_full(self) -> None:
        items = [self._insert_item(index, cadence_summary_json=None, media_fingerprint_json=None)[0]
                 for index in range(1, MAX_CONCURRENT_EVIDENCE_FILES + 2)]
        self._queue_unpaused_analysis(items[:-1])
        claims = []
        for index in range(MAX_CONCURRENT_EVIDENCE_FILES - 1):
            with open_db(self.config.paths.db_path) as db:
                claim = claim_next_evidence_work(db, worker_id=f"unit-{index}", lease_seconds=30,
                    max_running_files=MAX_CONCURRENT_EVIDENCE_FILES)
                assert claim is not None
                companion = extend_evidence_claim(db, claim, lease_seconds=30)
                assert companion is not None
                claims.append(claim)
        self._queue_unpaused_analysis(items[-1:])
        with open_db(self.config.paths.db_path) as db:
            db.execute(update(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == items[-1]).values(work_priority=0))

        def hold(candidate_claim: EvidenceWorkClaim) -> str | None:
            with open_db(self.config.paths.db_path) as database:
                return original_intake_hold(database, batch_id=candidate_claim.batch_id, priority=candidate_claim.work_priority,
                    allowed_running_item=candidate_claim.library_item_id, max_running_files=MAX_CONCURRENT_EVIDENCE_FILES)

        self.assertEqual([hold(claim) for claim in claims], [None] * len(claims))
        with open_db(self.config.paths.db_path) as db:
            db.execute(update(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == items[-1]).values(
                    retry_not_before=(datetime.now(UTC) + timedelta(hours=1)).isoformat()))
        with open_db(self.config.paths.db_path) as db:
            claim = claim_next_evidence_work(db, worker_id="last-unit", lease_seconds=30,
                max_running_files=MAX_CONCURRENT_EVIDENCE_FILES)
            assert claim is not None
            companion = extend_evidence_claim(db, claim, lease_seconds=30)
            assert companion is not None
            claims.append(claim)
        with open_db(self.config.paths.db_path) as db:
            db.execute(update(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == items[-1]).values(retry_not_before=None))
        entered = threading.Barrier(len(claims))

        def simultaneous_hold(owned: EvidenceWorkClaim) -> str | None:
            entered.wait(timeout=3)
            return hold(owned)

        with ThreadPoolExecutor(max_workers=len(claims)) as executor:
            holds = list(executor.map(simultaneous_hold, claims))
        victim = max(claims, key=lambda owned: owned.library_item_id)
        self.assertEqual([owned.library_item_id for owned, result in zip(claims, holds, strict=True)
                          if result == "higher_priority"], [victim.library_item_id])
        with open_db(self.config.paths.db_path) as db:
            db.execute(update(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == victim.library_item_id,
                library_item_evidence_state.c.evidence_kind != victim.evidence_kind).values(work_priority=0))
        protected_holds = [hold(owned) for owned in claims]
        self.assertIsNone(protected_holds[-1])
        self.assertEqual(protected_holds.count("higher_priority"), 1)
        selected = next(owned for owned, result in zip(claims, protected_holds, strict=True) if result == "higher_priority")
        with open_db(self.config.paths.db_path) as db:
            for kind in (CADENCE_EVIDENCE_KIND, MEDIA_FINGERPRINT_EVIDENCE_KIND):
                active = replace(selected, evidence_kind=kind)
                self.assertTrue(transition_evidence_work(db, active, work_status="queued"))
        self.assertTrue(all(hold(owned) is None for owned in claims if owned != selected))
        with open_db(self.config.paths.db_path) as db:
            urgent = claim_next_evidence_work(db, worker_id="urgent", lease_seconds=30,
                max_running_files=MAX_CONCURRENT_EVIDENCE_FILES)
        assert urgent is not None
        self.assertEqual(urgent.library_item_id, items[-1])

    def test_another_units_unclaimable_sibling_does_not_hold_admission(self) -> None:
        other, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        own, _path = self._insert_item(2, cadence_summary_json=None, media_fingerprint_json=None)
        self._queue_unpaused_analysis([other, own])
        with open_db(self.config.paths.db_path) as connection:
            connection.execute(update(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == other).values(work_priority=0))
        with open_db(self.config.paths.db_path) as connection:
            other_claim = claim_next_evidence_work(connection, worker_id="other", lease_seconds=30,
                max_running_files=MAX_CONCURRENT_EVIDENCE_FILES)
        with open_db(self.config.paths.db_path) as connection:
            own_claim = claim_next_evidence_work(connection, worker_id="own", lease_seconds=30,
                max_running_files=MAX_CONCURRENT_EVIDENCE_FILES)
        assert other_claim is not None and own_claim is not None
        self.assertEqual(own_claim.library_item_id, own)
        with open_db(self.config.paths.db_path) as connection:
            self.assertIsNone(original_intake_hold(connection, batch_id=own_claim.batch_id,
                priority=own_claim.work_priority, allowed_running_item=own_claim.library_item_id,
                max_running_files=MAX_CONCURRENT_EVIDENCE_FILES))
            connection.execute(update(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == own,
                library_item_evidence_state.c.evidence_kind != own_claim.evidence_kind).values(work_priority=0))
        with open_db(self.config.paths.db_path) as connection:
            self.assertEqual(original_intake_hold(connection, batch_id=own_claim.batch_id,
                priority=own_claim.work_priority, allowed_running_item=own_claim.library_item_id,
                max_running_files=MAX_CONCURRENT_EVIDENCE_FILES), "higher_priority")

    def test_active_runner_wakes_idle_units_for_externally_discovered_work(self) -> None:
        from mediaforce.ops.operator_work import BoundedEvidenceRunner

        items = [self._insert_item(index, cadence_summary_json=None, media_fingerprint_json=None)
                 for index in range(1, MAX_CONCURRENT_EVIDENCE_FILES + 2)]
        self._queue_unpaused_analysis([items[0][0]])
        empty = threading.Event()
        all_started = threading.Event()
        release = threading.Event()
        lock = threading.Lock()
        seen: set[Path] = set()
        process = self._signal_idle_units(empty)

        def analyze(path: Path, kind: str, **_kwargs: object) -> dict[str, object]:
            with lock:
                seen.add(path)
                if len(seen) == len(items) - 1:
                    all_started.set()
            if not release.wait(10):
                raise RuntimeError("The test did not release external work")
            return json.loads(self._cadence_summary_json() if kind == CADENCE_EVIDENCE_KIND else self._fingerprint_summary_json())

        deps = replace(self._deps(analyze), lease_seconds=EVIDENCE_JOB_LEASE_SECONDS,
                       heartbeat_seconds=EVIDENCE_JOB_HEARTBEAT_SECONDS)
        runner = BoundedEvidenceRunner(self.config.paths.config_path, deps=deps)
        with patch("mediaforce.library.evidence_worker.process_evidence_queue_once", side_effect=process), patch(
            "mediaforce.library.evidence_worker.discover_originals", return_value=0
        ):
            runner.start(max_work_items=None)
            try:
                self.assertTrue(empty.wait(5))
                self._queue_unpaused_analysis([item_id for item_id, _path in items[1:-1]])
                self.assertFalse(start_ready_evidence_work(self.config.paths.db_path, runner))
                self.assertTrue(all_started.wait(3), "External requests should use the idle file slots")
                with open_db(self.config.paths.db_path) as db:
                    unrequested = db.execute(select(library_item_evidence_state.c.work_status).where(
                        library_item_evidence_state.c.library_item_id == items[-1][0])).scalars().all()
                self.assertTrue(all(status is None for status in unrequested),
                    "An active autostart poll must not expand the original batch")
            finally:
                release.set()
                runner.join()

    def test_extend_claim_owns_the_next_kind_without_spending_an_attempt(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as db:
            start_evidence_work(db, self.config, "tv")
            resume_evidence_queue(db)
            primary = claim_next_evidence_work(db, worker_id="worker-a", lease_seconds=30)
        assert primary is not None
        with open_db(self.config.paths.db_path) as db:
            companion = extend_evidence_claim(db, primary, lease_seconds=30)
        assert companion is not None
        self.assertEqual(companion.library_item_id, item_id)
        self.assertNotEqual(companion.evidence_kind, primary.evidence_kind)
        self.assertEqual(companion.worker_id, primary.worker_id)
        self.assertEqual(companion.attempt_count, 0)
        with open_db(self.config.paths.db_path) as db:
            rows = db.execute(select(library_item_evidence_state.c.work_status)).scalars().all()
            competing = claim_next_evidence_work(db, worker_id="worker-b", lease_seconds=30)
        self.assertEqual(rows, ["running", "running"])
        self.assertIsNone(competing)

    def test_extend_claim_respects_priority_retry_ownership_and_pause(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        other_id, _path = self._insert_item(2, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as db:
            start_evidence_work(db, self.config, "tv")
            resume_evidence_queue(db)
            primary = claim_next_evidence_work(db, worker_id="worker-a", lease_seconds=30)
        assert primary is not None
        self.assertEqual(primary.library_item_id, item_id)
        with open_db(self.config.paths.db_path) as db:
            self.assertIsNone(extend_evidence_claim(db, replace(primary, worker_id="foreign"), lease_seconds=30))
            db.execute(update(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == other_id,
            ).values(work_priority=0))
        with open_db(self.config.paths.db_path) as db:
            self.assertIsNone(extend_evidence_claim(db, primary, lease_seconds=30))
            db.execute(update(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == other_id,
            ).values(work_priority=100))
            db.execute(update(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == item_id,
                library_item_evidence_state.c.evidence_kind != primary.evidence_kind,
            ).values(work_status="retry_wait", retry_not_before="2999-01-01T00:00:00+00:00"))
        with open_db(self.config.paths.db_path) as db:
            self.assertIsNone(extend_evidence_claim(db, primary, lease_seconds=30))
            db.execute(update(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == item_id,
                library_item_evidence_state.c.evidence_kind != primary.evidence_kind,
            ).values(work_status="queued", retry_not_before=None))
            pause_evidence_queue(db)
        with open_db(self.config.paths.db_path) as db:
            self.assertIsNone(extend_evidence_claim(db, primary, lease_seconds=30))
            resume_evidence_queue(db)
            db.execute(update(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == item_id,
                library_item_evidence_state.c.evidence_kind != primary.evidence_kind,
            ).values(work_reason="original_source_measurement"))
        with open_db(self.config.paths.db_path) as db:
            self.assertIsNone(extend_evidence_claim(db, primary, lease_seconds=30))

    def test_pair_shares_probe_and_commits_each_kind(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as db:
            start_evidence_work(db, self.config, "tv")
            resume_evidence_queue(db)
        payload = {"streams": [], "format": {"duration": "60"}}
        probe = Mock(return_value=payload)
        analyzer = Mock(side_effect=lambda _path, kind, **_kw: json.loads(
            self._cadence_summary_json() if kind == CADENCE_EVIDENCE_KIND else self._fingerprint_summary_json()))
        deps = replace(self._deps(analyzer), read_probe=probe)
        result = run_evidence_queue_until_blocked(config_path=self.config.paths.config_path,
                                                config=self.config, deps=deps, max_work_items=2)
        self.assertEqual(result["processed_count"], 2)
        self.assertEqual(analyzer.call_count, 2)
        probe.assert_called_once()
        self.assertTrue(all(call.kwargs["probe_payload"] is payload for call in analyzer.call_args_list))
        with open_db(self.config.paths.db_path) as db:
            rows = db.execute(select(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == item_id)).mappings().all()
        self.assertEqual({row["work_status"] for row in rows}, {"completed"})
        self.assertEqual({row["attempt_count"] for row in rows}, {0})

    def test_pair_analysis_failure_preserves_other_kind(self) -> None:
        self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as db:
            start_evidence_work(db, self.config, "tv")
            resume_evidence_queue(db)
        def analyze(_path: Path, kind: str, **_kwargs: object) -> dict[str, object]:
            if kind == CADENCE_EVIDENCE_KIND:
                raise RuntimeError("cadence decoder failed")
            return json.loads(self._fingerprint_summary_json())
        deps = replace(self._deps(analyze), read_probe=Mock(return_value={}))
        result = run_evidence_queue_until_blocked(config_path=self.config.paths.config_path,
                                                config=self.config, deps=deps, max_work_items=2)
        self.assertEqual(result["processed_count"], 2)
        with open_db(self.config.paths.db_path) as db:
            rows = {row["evidence_kind"]: row for row in db.execute(select(library_item_evidence_state)).mappings()}
        self.assertEqual(rows[CADENCE_EVIDENCE_KIND]["work_status"], "retry_wait")
        self.assertEqual(rows[CADENCE_EVIDENCE_KIND]["attempt_count"], 1)
        self.assertEqual(rows[MEDIA_FINGERPRINT_EVIDENCE_KIND]["work_status"], "completed")

    def test_pair_yields_unstarted_kind_to_new_priority_work(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        other_id, _path = self._insert_item(2, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as db:
            start_evidence_work(db, self.config, "tv/show/item-1.mkv")
            resume_evidence_queue(db)
        calls: list[str] = []
        def analyze(_path: Path, kind: str, **_kwargs: object) -> dict[str, object]:
            calls.append(kind)
            with open_db(self.config.paths.db_path) as database:
                queue_decision_evidence_work(database, self.config, "tv/show/item-2.mkv",
                    library_item_ids=[other_id], evidence_kind=CADENCE_EVIDENCE_KIND, work_reason="encode_safety")
            return json.loads(self._cadence_summary_json())
        deps = self._deps(analyze)
        self.assertEqual(process_evidence_queue_once(config_path=self.config.paths.config_path,
            config=self.config, deps=deps, max_work_items=2), 1)
        self.assertEqual(len(calls), 1)
        with open_db(self.config.paths.db_path) as db:
            sibling = db.execute(select(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == item_id,
                library_item_evidence_state.c.evidence_kind != calls[0])).mappings().one()
            next_claim = claim_next_evidence_work(db, worker_id="worker-next", lease_seconds=30)
        self.assertEqual(sibling["work_status"], "queued")
        self.assertEqual(sibling["attempt_count"], 0)
        assert next_claim is not None
        self.assertEqual(next_claim.library_item_id, other_id)

    def test_elected_parallel_companion_keeps_its_finished_result_through_validation(self) -> None:
        from mediaforce.library.evidence_worker import observe_file

        items = [self._insert_item(index, cadence_summary_json=None, media_fingerprint_json=None)[0]
                 for index in range(1, MAX_CONCURRENT_EVIDENCE_FILES + 2)]
        self._queue_unpaused_analysis(items[:-1])
        peers = []
        for index in range(MAX_CONCURRENT_EVIDENCE_FILES - 1):
            with open_db(self.config.paths.db_path) as db:
                peer = claim_next_evidence_work(db, worker_id=f"peer-{index}", lease_seconds=30,
                    max_running_files=MAX_CONCURRENT_EVIDENCE_FILES)
                assert peer is not None
                peers.append(peer)
                self.assertIsNotNone(extend_evidence_claim(db, peer, lease_seconds=30))
        measured = []
        during_validation = []

        def analyze(_path: Path, kind: str, **_kwargs: object) -> dict[str, object]:
            measured.append(kind)
            self._queue_unpaused_analysis(items[-1:])
            with open_db(self.config.paths.db_path) as urgent_database:
                urgent_database.execute(update(library_item_evidence_state).where(
                    library_item_evidence_state.c.library_item_id == items[-1]).values(work_priority=0))
            return json.loads(self._cadence_summary_json() if kind == CADENCE_EVIDENCE_KIND else self._fingerprint_summary_json())

        def observe(path: Path) -> dict[str, object]:
            result = observe_file(path)
            if measured:
                with open_db(self.config.paths.db_path) as validation_database:
                    during_validation.extend(original_intake_hold(validation_database, batch_id=running_peer.batch_id,
                        priority=running_peer.work_priority, allowed_running_item=running_peer.library_item_id,
                        max_running_files=MAX_CONCURRENT_EVIDENCE_FILES) for running_peer in peers)
                    active = validation_database.execute(select(library_item_evidence_state.c.work_status).where(
                        library_item_evidence_state.c.library_item_id == items[-2],
                        library_item_evidence_state.c.evidence_kind == measured[0])).scalar_one()
                    self.assertEqual(active, "running")
            return result

        with patch("mediaforce.library.evidence_worker.observe_file", side_effect=observe):
            count = process_evidence_queue_once(config_path=self.config.paths.config_path, config=self.config,
                deps=self._deps(analyze), max_work_items=None, max_running_files=MAX_CONCURRENT_EVIDENCE_FILES)
        self.assertEqual(count, 1)
        self.assertEqual(len(measured), 1)
        self.assertEqual(during_validation, [None] * len(peers))
        with open_db(self.config.paths.db_path) as db:
            rows = db.execute(select(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == items[-2])).mappings().all()
            next_claim = claim_next_evidence_work(db, worker_id="next", lease_seconds=30,
                max_running_files=MAX_CONCURRENT_EVIDENCE_FILES)
        self.assertEqual({row["evidence_kind"]: row["work_status"] for row in rows},
            {kind: "completed" if kind == measured[0] else "queued"
             for kind in (CADENCE_EVIDENCE_KIND, MEDIA_FINGERPRINT_EVIDENCE_KIND)})
        self.assertEqual([row["attempt_count"] for row in rows if row["evidence_kind"] != measured[0]], [0])
        assert next_claim is not None
        self.assertEqual(next_claim.library_item_id, items[-1])

    def test_shared_probe_failure_spends_each_rows_own_attempt(self) -> None:
        self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as db:
            start_evidence_work(db, self.config, "tv")
            resume_evidence_queue(db)
        analyze = Mock()
        deps = replace(self._deps(analyze), read_probe=Mock(side_effect=RuntimeError("probe failed")))
        self.assertEqual(process_evidence_queue_once(config_path=self.config.paths.config_path,
            config=self.config, deps=deps, max_work_items=2), 2)
        analyze.assert_not_called()
        with open_db(self.config.paths.db_path) as db:
            rows = db.execute(select(library_item_evidence_state)).mappings().all()
        self.assertEqual({row["work_status"] for row in rows}, {"retry_wait"})
        self.assertEqual({row["attempt_count"] for row in rows}, {1})

    def test_no_computer_defers_only_the_primary_row(self) -> None:
        self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as db:
            start_evidence_work(db, self.config, "tv")
            resume_evidence_queue(db)
        deps = self._deps(Mock())
        with patch("mediaforce.library.evidence_worker._analysis_target", return_value=None):
            self.assertEqual(process_evidence_queue_once(config_path=self.config.paths.config_path,
                config=self.config, deps=deps, max_work_items=2), 1)
        with open_db(self.config.paths.db_path) as db:
            statuses = db.execute(select(library_item_evidence_state.c.work_status)).scalars().all()
        self.assertEqual(sorted(statuses), ["queued", "waiting_host"])

    def test_batch_limit_caps_root_scope(self) -> None:
        self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        self._insert_item(2, cadence_summary_json=None, media_fingerprint_json=None)

        with open_db(self.config.paths.db_path) as connection:
            summary = start_evidence_work(connection, self.config, "tv", limit=1)

        self.assertEqual(summary["item_count"], 1)
        self.assertEqual(summary["counts"], {"queued": 1})
        self.assertEqual(summary["scope"]["work_limit"], 1)

    def test_fingerprint_preparation_starts_with_bounded_technical_representatives(self) -> None:
        item_ids = [
            self._insert_item(
                index,
                cadence_summary_json=self._cadence_summary_json(),
                media_fingerprint_json=None,
            )[0]
            for index in range(1, 4)
        ]

        with open_db(self.config.paths.db_path) as connection:
            summary = start_evidence_work(
                connection,
                self.config,
                "tv/show",
                evidence_kinds=[MEDIA_FINGERPRINT_EVIDENCE_KIND],
                limit=25,
            )
            queued_rows = connection.execute(
                select(
                    library_item_evidence_state.c.library_item_id,
                    library_item_evidence_state.c.work_priority,
                    library_item_evidence_state.c.work_reason,
                ).where(
                    library_item_evidence_state.c.library_item_id.in_(item_ids),
                    library_item_evidence_state.c.evidence_kind == MEDIA_FINGERPRINT_EVIDENCE_KIND,
                    library_item_evidence_state.c.work_status == "queued",
                )
            ).mappings().fetchall()

        acquisition = summary["scope"]["fingerprint_acquisition"]
        self.assertEqual(summary["item_count"], 1)
        self.assertEqual(acquisition["phase"], "technical_representatives")
        self.assertEqual(acquisition["candidate_count"], 1)
        self.assertEqual(acquisition["intentionally_unqueued_count"], 2)
        self.assertEqual(
            [
                (row["work_priority"], row["work_reason"])
                for row in queued_rows
            ],
            [(70, "representative_technical_coverage")],
        )

    def test_decision_evidence_prepares_only_the_affected_item(self) -> None:
        first_item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        second_item_id, _path = self._insert_item(2, cadence_summary_json=None, media_fingerprint_json=None)

        with open_db(self.config.paths.db_path) as connection:
            prepared = queue_decision_evidence_work(
                connection,
                self.config,
                "tv/show/item-2.mkv",
                library_item_ids=[second_item_id],
                evidence_kind=CADENCE_EVIDENCE_KIND,
                work_reason="sample_safety",
            )
            rows = connection.execute(
                select(
                    library_item_evidence_state.c.library_item_id,
                    library_item_evidence_state.c.evidence_kind,
                    library_item_evidence_state.c.work_status,
                    library_item_evidence_state.c.work_priority,
                    library_item_evidence_state.c.work_reason,
                )
                .where(library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND)
                .order_by(library_item_evidence_state.c.library_item_id)
            ).mappings().fetchall()

        self.assertEqual(prepared["required_count"], 1)
        self.assertEqual(prepared["work"]["status"], "queued")
        self.assertEqual(prepared["work"]["item_count"], 1)
        self.assertEqual(
            [dict(row) for row in rows],
            [
                {
                    "library_item_id": first_item_id,
                    "evidence_kind": CADENCE_EVIDENCE_KIND,
                    "work_status": None,
                    "work_priority": 100,
                    "work_reason": None,
                },
                {
                    "library_item_id": second_item_id,
                    "evidence_kind": CADENCE_EVIDENCE_KIND,
                    "work_status": "queued",
                    "work_priority": 0,
                    "work_reason": "sample_safety",
                },
            ],
        )

    def test_production_cadence_checks_start_without_pressing_start(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)

        with open_db(self.config.paths.db_path) as connection:
            partition = cadence_queue_partition(
                connection,
                self.config,
                "tv/show",
                library_item_ids=[item_id],
                work_reason="encode_safety",
            )
            summary = evidence_queue_summary(connection)

        self.assertEqual(partition.analysis_queued_item_ids, frozenset({item_id}))
        self.assertFalse(summary["is_paused"])
        self.assertEqual(summary["status"], "queued")

    def test_sample_cadence_checks_start_without_pressing_start(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)

        with open_db(self.config.paths.db_path) as connection:
            blocker = cadence_evidence_blocker(connection, self.config, "tv/show", library_item_ids=[item_id],
                decision_label="queueing this sample", work_reason="sample_safety")
            payload = app_window_payload(connection, library_types=self.config.library_type_map, season_cards=[],
                computers=[], controller_storage={"mounts": []}, storage_admits_work=True,
                observed_at=datetime(2026, 11, 17, tzinfo=UTC))
            claim = claim_next_evidence_work(connection, worker_id="evidence-autostart", lease_seconds=30)

        assert blocker is not None
        self.assertEqual(blocker["code"], "cadence_analysis_required")
        self.assertFalse(blocker["evidence_work"]["is_paused"])
        self.assertEqual(payload["work"]["paused_check_seasons"], [])
        assert claim is not None
        self.assertEqual(claim.library_item_id, item_id)

    def test_ready_evidence_work_starts_the_runner_only_when_runnable(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        runner = Mock(active=False)
        runner.wake.return_value = False
        runner.prepare_background_work.return_value = 0
        runner.start.return_value = True

        self.assertFalse(start_ready_evidence_work(self.config.paths.db_path, runner))
        with open_db(self.config.paths.db_path) as connection:
            cadence_queue_partition(
                connection,
                self.config,
                "tv/show",
                library_item_ids=[item_id],
                work_reason="encode_safety",
            )
        runner.prepare_background_work.side_effect = RuntimeError("discovery unavailable")
        with open_db(self.config.paths.db_path) as connection:
            set_background_work_paused(connection, is_paused=True)
            connection.commit()
            before = connection.exec_driver_sql("PRAGMA data_version").scalar_one()
            runner.reset_mock()
            assert not start_ready_evidence_work(self.config.paths.db_path, runner)
            assert connection.exec_driver_sql("PRAGMA data_version").scalar_one() == before
            runner.prepare_background_work.assert_not_called()
            runner.wake.assert_not_called()
            set_background_work_paused(connection, is_paused=False)
        self.assertTrue(start_ready_evidence_work(self.config.paths.db_path, runner))
        runner.start.assert_called_once_with(max_work_items=None)

        runner.reset_mock()
        runner.active = True
        runner.wake.return_value = True
        self.assertFalse(start_ready_evidence_work(self.config.paths.db_path, runner))
        runner.active = False
        runner.wake.return_value = False
        with open_db(self.config.paths.db_path) as connection:
            pause_evidence_queue(connection)
        self.assertFalse(start_ready_evidence_work(self.config.paths.db_path, runner))
        runner.start.assert_not_called()

    def test_cadence_decision_blocker_queues_only_missing_safety_evidence(self) -> None:
        first_item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        second_item_id, _path = self._insert_item(
            2,
            cadence_summary_json=self._cadence_summary_json(),
            media_fingerprint_json=None,
        )

        with open_db(self.config.paths.db_path) as connection:
            blocker = cadence_evidence_blocker(
                connection,
                self.config,
                "tv/show",
                library_item_ids=[first_item_id, second_item_id],
                decision_label="queueing production",
                work_reason="encode_safety",
            )
            rows = connection.execute(
                select(
                    library_item_evidence_state.c.library_item_id,
                    library_item_evidence_state.c.work_status,
                    library_item_evidence_state.c.work_reason,
                )
                .where(library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND)
                .order_by(library_item_evidence_state.c.library_item_id)
            ).mappings().fetchall()

        self.assertEqual(blocker["code"], "cadence_analysis_required")
        self.assertEqual(blocker["affected_item_count"], 1)
        self.assertEqual(
            [dict(row) for row in rows],
            [
                {
                    "library_item_id": first_item_id,
                    "work_status": "queued",
                    "work_reason": "encode_safety",
                },
                {
                    "library_item_id": second_item_id,
                    "work_status": None,
                    "work_reason": None,
                },
            ],
        )

    def test_native_read_and_resume_preserve_the_paused_evidence_batch_and_terminal_rows(self) -> None:
        queued_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        merged_id, _path = self._insert_item(2, cadence_summary_json=None, media_fingerprint_json=None)
        failed_id, _path = self._insert_item(3, cadence_summary_json=None, media_fingerprint_json=None)
        cancelled_id, _path = self._insert_item(4, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as connection:
            cadence_evidence_blocker(connection, self.config, "tv/show/item-1.mkv", library_item_ids=[queued_id],
                decision_label="queueing this sample", work_reason="sample_safety")
            paused_batch = pause_evidence_queue(connection)["batch_id"]
            queue_decision_evidence_work(connection, self.config, "tv/show/item-2.mkv", library_item_ids=[merged_id],
                evidence_kind=CADENCE_EVIDENCE_KIND, work_reason="encode_safety")
            connection.execute(update(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == failed_id,
                library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND,
            ).values(work_batch_id=paused_batch, work_status="failed", attempt_count=3))
            connection.execute(update(library_item_evidence_state).where(
                library_item_evidence_state.c.library_item_id == cancelled_id,
                library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND,
            ).values(work_batch_id=paused_batch, work_status="cancelled", attempt_count=2))
            payload = app_window_payload(connection, library_types=self.config.library_type_map, season_cards=[],
                computers=[], controller_storage={"mounts": []}, storage_admits_work=True,
                observed_at=datetime(2026, 10, 29, tzinfo=UTC))
            after_read = evidence_queue_summary(connection)
            active_batches = connection.execute(select(library_item_evidence_state.c.work_batch_id).where(
                library_item_evidence_state.c.library_item_id.in_([queued_id, merged_id]),
                library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND,
            )).scalars().all()

        resume_encode_queue_action(connection_factory=lambda: open_db(self.config.paths.db_path), config=self.config,
            now_iso=lambda: "2026-10-29T12:00:00+00:00")
        with open_db(self.config.paths.db_path) as connection:
            resumed = app_window_payload(connection, library_types=self.config.library_type_map, season_cards=[],
                computers=[], controller_storage={"mounts": []}, storage_admits_work=True,
                observed_at=datetime(2026, 10, 29, tzinfo=UTC))
            claim = claim_next_evidence_work(connection, worker_id="native-resume", lease_seconds=30)
            terminal = connection.execute(select(
                library_item_evidence_state.c.library_item_id,
                library_item_evidence_state.c.work_status,
                library_item_evidence_state.c.attempt_count,
            ).where(library_item_evidence_state.c.library_item_id.in_([failed_id, cancelled_id]),
                library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND).order_by(
                library_item_evidence_state.c.library_item_id)).all()

        self.assertEqual(after_read["batch_id"], paused_batch)
        self.assertTrue(after_read["is_paused"])
        self.assertEqual(active_batches, [paused_batch, paused_batch])
        self.assertIsNotNone(claim)
        assert claim is not None
        self.assertEqual(claim.batch_id, paused_batch)
        self.assertIn(claim.library_item_id, {queued_id, merged_id})
        self.assertEqual(terminal, [(failed_id, "failed", 3), (cancelled_id, "cancelled", 2)])
        self.assertEqual([season["prefix"] for season in payload["work"]["paused_check_seasons"]], ["tv/show"])
        self.assertEqual(resumed["work"]["paused_check_seasons"], [])

    def test_cadence_decision_blocker_does_not_requeue_measured_blocked_cadence(self) -> None:
        item_id, _path = self._insert_item(
            1,
            cadence_summary_json=self._blocked_cadence_summary_json(),
            media_fingerprint_json=None,
        )

        with open_db(self.config.paths.db_path) as connection:
            blocker = cadence_evidence_blocker(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                library_item_ids=[item_id],
                decision_label="queueing this sample",
                work_reason="sample_safety",
            )
            row = connection.execute(
                select(
                    library_item_evidence_state.c.work_status,
                    library_item_evidence_state.c.work_reason,
                ).where(
                    library_item_evidence_state.c.library_item_id == item_id,
                    library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND,
                )
            ).mappings().one()

        self.assertEqual(blocker["code"], "cadence_unresolved")
        self.assertEqual(blocker["affected_item_count"], 1)
        self.assertEqual(dict(row), {"work_status": None, "work_reason": None})

    def test_cadence_safety_partition_separates_cleared_blocked_and_required_items(self) -> None:
        cleared_item_id, _path = self._insert_item(
            1,
            cadence_summary_json=self._cadence_summary_json(),
            media_fingerprint_json=None,
        )
        blocked_item_id, _path = self._insert_item(
            2,
            cadence_summary_json=self._blocked_cadence_summary_json(),
            media_fingerprint_json=None,
        )
        required_item_id, _path = self._insert_item(
            3,
            cadence_summary_json=None,
            media_fingerprint_json=None,
        )

        with open_db(self.config.paths.db_path) as connection:
            partition = cadence_safety_partition(
                connection,
                library_item_ids=[cleared_item_id, blocked_item_id, required_item_id],
                synchronize=True,
            )

        self.assertEqual(partition.cleared_item_ids, frozenset({cleared_item_id}))
        self.assertEqual(partition.blocked_item_ids, frozenset({blocked_item_id}))
        self.assertEqual(partition.evidence_required_item_ids, frozenset({required_item_id}))
        self.assertEqual(
            partition.excluded_item_ids,
            frozenset({blocked_item_id, required_item_id}),
        )

    def test_cadence_safety_partition_projects_missing_state_without_writing_on_read(self) -> None:
        item_id, _path = self._insert_item(
            1,
            cadence_summary_json=self._cadence_summary_json(),
            media_fingerprint_json=None,
        )
        with open_db(self.config.paths.db_path) as connection:
            connection.execute(
                library_item_evidence_state.delete().where(
                    library_item_evidence_state.c.library_item_id == item_id,
                    library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND,
                )
            )
            partition = cadence_safety_partition(
                connection,
                library_item_ids=[item_id],
                synchronize=False,
            )
            persisted_row = connection.execute(
                select(library_item_evidence_state.c.library_item_id).where(
                    library_item_evidence_state.c.library_item_id == item_id,
                    library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND,
                )
            ).fetchone()

        self.assertEqual(partition.cleared_item_ids, frozenset({item_id}))
        self.assertIsNone(persisted_row)

    def test_decision_evidence_is_claimed_before_manual_backfill(self) -> None:
        first_item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        second_item_id, _path = self._insert_item(2, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as connection:
            start_evidence_work(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                evidence_kinds=[CADENCE_EVIDENCE_KIND],
            )
            queue_decision_evidence_work(
                connection,
                self.config,
                "tv/show/item-2.mkv",
                library_item_ids=[second_item_id],
                evidence_kind=CADENCE_EVIDENCE_KIND,
                work_reason="encode_safety",
            )
            resume_evidence_queue(connection)
        with open_db(self.config.paths.db_path) as connection:
            claim = claim_next_evidence_work(connection, worker_id="worker-a", lease_seconds=30)

        self.assertIsNotNone(claim)
        assert claim is not None
        with open_db(self.config.paths.db_path) as connection:
            queued_priority = connection.execute(select(library_item_evidence_state.c.work_priority).where(
                library_item_evidence_state.c.library_item_id == second_item_id,
                library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND,
            )).scalar_one()
        self.assertEqual(claim.work_priority, queued_priority)
        self.assertEqual(claim.library_item_id, second_item_id)
        self.assertNotEqual(claim.library_item_id, first_item_id)

    def test_decision_request_does_not_reset_same_source_failure_budget(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as connection:
            source_fingerprint = connection.execute(
                select(library_items.c.content_version_fingerprint).where(library_items.c.id == item_id)
            ).scalar_one()
            connection.execute(
                update(library_item_evidence_state)
                .where(
                    library_item_evidence_state.c.library_item_id == item_id,
                    library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND,
                )
                .values(
                    work_batch_id="old-batch",
                    work_status="failed",
                    work_source_fingerprint=source_fingerprint,
                    attempt_count=3,
                    last_error="decoder failed",
                )
            )
            prepared = queue_decision_evidence_work(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                library_item_ids=[item_id],
                evidence_kind=CADENCE_EVIDENCE_KIND,
                work_reason="sample_safety",
            )
            row = connection.execute(
                select(
                    library_item_evidence_state.c.work_status,
                    library_item_evidence_state.c.work_priority,
                    library_item_evidence_state.c.attempt_count,
                    library_item_evidence_state.c.last_error,
                ).where(
                    library_item_evidence_state.c.library_item_id == item_id,
                    library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND,
                )
            ).mappings().one()

        self.assertEqual(prepared["work"]["status"], "idle")
        self.assertEqual(prepared["prepared_count"], 0)
        self.assertEqual(prepared["terminal_failure_count"], 1)
        self.assertEqual(
            dict(row),
            {
                "work_status": "failed",
                "work_priority": 0,
                "attempt_count": 3,
                "last_error": "decoder failed",
            },
        )

        with open_db(self.config.paths.db_path) as connection:
            blocker = cadence_evidence_blocker(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                library_item_ids=[item_id],
                decision_label="queueing this sample",
                work_reason="sample_safety",
            )

        self.assertEqual(blocker["code"], "cadence_analysis_failed")
        self.assertEqual(blocker["affected_item_count"], 1)

    def test_zero_candidate_batch_completes_without_claims(self) -> None:
        self._insert_item(
            1,
            cadence_summary_json=self._cadence_summary_json(),
            media_fingerprint_json=self._fingerprint_summary_json(),
        )

        with open_db(self.config.paths.db_path) as connection:
            summary = start_evidence_work(connection, self.config, "tv/show/item-1.mkv")

        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["item_count"], 0)
        self.assertEqual(summary["remaining_count"], 0)

    def test_restart_recovery_requeues_owned_work(self) -> None:
        self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as connection:
            start_evidence_work(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                evidence_kinds=[CADENCE_EVIDENCE_KIND],
            )
            resume_evidence_queue(connection)
        with open_db(self.config.paths.db_path) as connection:
            claim = claim_next_evidence_work(connection, worker_id="worker-a", lease_seconds=30)
        with open_db(self.config.paths.db_path) as connection:
            recovered = recover_evidence_queue(connection, reclaim_all_running=True)
            summary = evidence_queue_summary(connection)

        self.assertIsNotNone(claim)
        self.assertEqual(recovered, 1)
        self.assertEqual(summary["counts"], {"queued": 1})

    def test_expired_lease_recovers_without_forcing_live_claims(self) -> None:
        self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        claimed_at = datetime(2026, 7, 19, 12, 0, tzinfo=UTC)
        with open_db(self.config.paths.db_path) as connection:
            start_evidence_work(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                evidence_kinds=[CADENCE_EVIDENCE_KIND],
            )
            resume_evidence_queue(connection)
        with open_db(self.config.paths.db_path) as connection:
            claim = claim_next_evidence_work(
                connection,
                worker_id="worker-a",
                lease_seconds=10,
                now=claimed_at,
            )
        with open_db(self.config.paths.db_path) as connection:
            live_recovery = recover_evidence_queue(
                connection,
                now=claimed_at + timedelta(seconds=5),
            )
            expired_recovery = recover_evidence_queue(
                connection,
                now=claimed_at + timedelta(seconds=11),
            )

        self.assertIsNotNone(claim)
        self.assertEqual(live_recovery, 0)
        self.assertEqual(expired_recovery, 1)

    def test_unavailable_library_does_not_consume_a_batch_or_hold_other_libraries(self) -> None:
        first, _ = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        second, _ = self._insert_item(2, cadence_summary_json=None, media_fingerprint_json=None)
        available, _ = self._insert_item(3, cadence_summary_json=None, media_fingerprint_json=None)
        self.config.raw["media"]["libraries"].append(
            {"key": "movies", "path": str(self.media_root), "type": "movies", "availability": "production"}
        )
        with open_db(self.config.paths.db_path) as db:
            start_evidence_work(db, self.config, "tv/show", evidence_kinds=[CADENCE_EVIDENCE_KIND])
            resume_evidence_queue(db)
            db.execute(update(library_items).where(library_items.c.id == available).values(media_root="movies"))
        self.config.raw["remote_hosts"] = [{"host": "movies.example", "mode": "ssh", "allowed_libraries": ["movies"],
            "source_roots": {"movies": str(self.media_root)}}]
        analyzer = Mock(return_value=json.loads(self._cadence_summary_json()))
        deps = self._deps(analyzer)
        deps.evidence_host_rows = lambda _config: [{"key": "movies.example", "available": True, "capabilities": ["encode_queue"]}]

        def target(_config: MediaforceConfig, claim: EvidenceWorkClaim, path: Path, *_args: object) -> SimpleNamespace | None:
            return SimpleNamespace(source_path=path, command_runner=None) if claim.media_root == "movies" else None

        with patch("mediaforce.library.evidence_worker._analysis_target", side_effect=target):
            result = run_evidence_queue_until_blocked(config_path=self.config.paths.config_path,
                config=self.config, deps=deps, max_work_items=25)
        with open_db(self.config.paths.db_path) as db:
            states = {row["library_item_id"]: row for row in db.execute(
                select(library_item_evidence_state).where(library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND)
            ).mappings()}
        self.assertEqual(result["processed_count"], 1)
        self.assertEqual(states[first]["work_status"], "waiting_host")
        self.assertEqual(states[second]["work_status"], "waiting_host")
        self.assertEqual(states[second]["attempt_count"], 0)
        self.assertEqual(states[available]["work_status"], "completed")
        analyzer.assert_called_once()

    def test_automatic_runner_stops_instead_of_deferring_every_offline_file(self) -> None:
        from mediaforce.ops.operator_work import BoundedEvidenceRunner
        self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        self._insert_item(2, cadence_summary_json=None, media_fingerprint_json=None)
        self.config.raw["remote_hosts"] = [{"host": "offline.example", "mode": "ssh", "source_roots": {"tv": str(self.media_root)}}]
        deps = self._deps(Mock(side_effect=AssertionError("offline computer")))
        deps.evidence_host_rows = lambda _config: [{"key": "offline.example", "available": False}]
        runner = BoundedEvidenceRunner(self.config.paths.config_path, deps=deps)
        runner.prepare_background_work()
        with patch("mediaforce.encoding.remote_media.run_remote_command", side_effect=AssertionError("no real SSH")):
            runner._run(max_work_items=None)
        with open_db(self.config.paths.db_path) as db:
            statuses = list(db.execute(select(library_item_evidence_state.c.work_status)).scalars())
        self.assertEqual(statuses.count("waiting_host"), 2)
        self.assertNotIn("queued", statuses)

    def test_restart_reclaims_only_a_positively_dead_local_owner(self) -> None:
        self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        now = datetime.now(UTC)
        for owner, error, expected in (("local:431:old-thread", ProcessLookupError(), 1),
                                       ("local:431:old-thread", None, 0),
                                       ("local:431:old-thread", PermissionError(), 0),
                                       ("elsewhere:431:old-thread", ProcessLookupError(), 0),
                                       ("local:invalid:old-thread", ProcessLookupError(), 0),
                                       ("local:0:old-thread", ProcessLookupError(), 0)):
            with self.subTest(owner=owner, error=error):
                with open_db(self.config.paths.db_path) as db:
                    start_evidence_work(db, self.config, "tv/show/item-1.mkv", evidence_kinds=[CADENCE_EVIDENCE_KIND])
                    resume_evidence_queue(db)
                with open_db(self.config.paths.db_path) as db:
                    claim = claim_next_evidence_work(db, worker_id=owner, lease_seconds=300, now=now)
                self.assertIsNotNone(claim)
                with patch("mediaforce.library.evidence_queue.socket.gethostname", return_value="local"), patch(
                    "mediaforce.library.evidence_queue.os.kill", side_effect=error
                ) as probe, open_db(self.config.paths.db_path) as db:
                    recovered = recover_evidence_queue(db, now=now + timedelta(seconds=1))
                    self.assertEqual(recovered, expected)
                    if not owner.startswith("local:431:"):
                        probe.assert_not_called()
                    recover_evidence_queue(db, reclaim_all_running=True)
                    cancel_evidence_queue(db)

    def test_classification_only_work_is_claimed_before_media_analysis(self) -> None:
        analysis_item_id, _path = self._insert_item(
            1,
            cadence_summary_json=None,
            media_fingerprint_json=self._fingerprint_summary_json(),
        )
        classification_item_id, _path = self._insert_item(
            2,
            cadence_summary_json=self._cadence_summary_json(),
            media_fingerprint_json=self._fingerprint_summary_json(),
        )
        with open_db(self.config.paths.db_path) as connection:
            connection.execute(
                update(library_item_evidence_state)
                .where(
                    library_item_evidence_state.c.library_item_id == classification_item_id,
                    library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND,
                )
                .values(policy_hash="sha256:old-policy")
            )
            rebuild_library_item_evidence_states(connection, library_item_ids=[classification_item_id])
            start_evidence_work(
                connection,
                self.config,
                "tv",
                evidence_kinds=[CADENCE_EVIDENCE_KIND],
            )
            resume_evidence_queue(connection)
        with open_db(self.config.paths.db_path) as connection:
            claim = claim_next_evidence_work(connection, worker_id="worker-a", lease_seconds=30, excluded_media_roots={"tv"})

        self.assertIsNotNone(claim)
        self.assertNotEqual(analysis_item_id, classification_item_id)
        self.assertEqual(claim.library_item_id, classification_item_id)
        self.assertEqual(claim.evidence_state, EVIDENCE_STATE_CLASSIFICATION_REQUIRED)

    def test_attempt_start_rejects_lost_claim_ownership(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as connection:
            start_evidence_work(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                evidence_kinds=[CADENCE_EVIDENCE_KIND],
            )
            resume_evidence_queue(connection)
        with open_db(self.config.paths.db_path) as connection:
            claim = claim_next_evidence_work(connection, worker_id="worker-a", lease_seconds=30)
        self.assertIsNotNone(claim)

        with open_db(self.config.paths.db_path) as connection:
            active_claim = mark_evidence_attempt_started(
                connection,
                replace(claim, worker_id="worker-b"),
            )
            state = load_library_item_evidence_states(connection, item_id)[CADENCE_EVIDENCE_KIND]

        self.assertIsNone(active_claim)
        self.assertEqual(state["attempt_count"], 0)

    def test_policy_only_reclassification_uses_no_media_analyzer(self) -> None:
        item_id, _path = self._insert_item(
            1,
            cadence_summary_json=self._cadence_summary_json(),
            media_fingerprint_json=self._fingerprint_summary_json(),
        )
        with open_db(self.config.paths.db_path) as connection:
            connection.execute(
                update(library_item_evidence_state)
                .where(
                    library_item_evidence_state.c.library_item_id == item_id,
                    library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND,
                )
                .values(policy_hash="sha256:old-policy")
            )
            rebuild_library_item_evidence_states(connection, library_item_ids=[item_id])
            states = load_library_item_evidence_states(connection, item_id)
            start_evidence_work(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                evidence_kinds=[CADENCE_EVIDENCE_KIND],
            )
            resume_evidence_queue(connection)
        analyze_mock = Mock(side_effect=AssertionError("unexpected media analysis"))

        processed = process_evidence_queue_once(
            config_path=self.config.paths.config_path,
            deps=self._deps(analyze_mock),
        )

        with open_db(self.config.paths.db_path) as connection:
            refreshed = load_library_item_evidence_states(connection, item_id)
            summary = evidence_queue_summary(connection)
        self.assertEqual(states[CADENCE_EVIDENCE_KIND]["state"], EVIDENCE_STATE_CLASSIFICATION_REQUIRED)
        self.assertTrue(processed)
        analyze_mock.assert_not_called()
        self.assertEqual(refreshed[CADENCE_EVIDENCE_KIND]["state"], EVIDENCE_STATE_CURRENT)
        self.assertEqual(summary["status"], "completed")

    def test_stale_unknown_cadence_clears_by_reclassification_without_media_analysis(self) -> None:
        stale = json.loads(self._cadence_summary_json())
        stale["probe"]["idet_required"] = True
        stale["analysis"].update({
            "progressive_frames": 514,
            "undetermined_frames": 89,
            "sampled_frames": 603,
            "measured_range_count": 3,
            "ranges": [
                {"start_seconds": float(start), "end_seconds": float(start) + 8.0, "frame_limit": 201,
                 "sampled_frames": 201, "status": "measured"}
                for start in (10, 20, 30)
            ],
        })
        # Stored by the classifier before idet's undetermined warm-up frames stopped counting against progressive.
        stale["decision"] = {**unavailable_cadence_summary("older rule")["decision"], "coverage": 1.0}
        item_id, _path = self._insert_item(1, cadence_summary_json=json.dumps(stale), media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as connection:
            held = cadence_queue_partition(
                connection,
                self.config,
                "tv/show",
                library_item_ids=[item_id],
                work_reason="encode_safety",
            )
        analyze_mock = Mock(side_effect=AssertionError("unexpected media analysis"))

        processed = process_evidence_queue_once(
            config_path=self.config.paths.config_path,
            deps=self._deps(analyze_mock),
        )

        with open_db(self.config.paths.db_path) as connection:
            cleared = cadence_safety_partition(connection, library_item_ids=[item_id], synchronize=False)
        self.assertEqual(held.analysis_queued_item_ids, frozenset({item_id}))
        self.assertTrue(processed)
        analyze_mock.assert_not_called()
        self.assertEqual(cleared.cleared_item_ids, frozenset({item_id}))

    def test_concurrently_resolved_evidence_skips_media_analysis(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as connection:
            start_evidence_work(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                evidence_kinds=[CADENCE_EVIDENCE_KIND],
            )
            resume_evidence_queue(connection)
            connection.execute(
                update(library_items)
                .where(library_items.c.id == item_id)
                .values(cadence_summary_json=self._cadence_summary_json())
            )
            item = connection.execute(
                select(library_items).where(library_items.c.id == item_id)
            ).mappings().one()
            sync_library_item_evidence_state(
                connection,
                item,
                CADENCE_EVIDENCE_KIND,
                preserve_source_identity=False,
                preserve_policy_identity=False,
            )
        analyze_mock = Mock(side_effect=AssertionError("unexpected media analysis"))

        processed = process_evidence_queue_once(
            config_path=self.config.paths.config_path,
            deps=self._deps(analyze_mock),
        )

        with open_db(self.config.paths.db_path) as connection:
            state = load_library_item_evidence_states(connection, item_id)[CADENCE_EVIDENCE_KIND]
        self.assertTrue(processed)
        analyze_mock.assert_not_called()
        self.assertEqual(state["work_status"], "completed")
        self.assertEqual(state["attempt_count"], 0)

    def test_analysis_runs_without_sqlite_write_transaction_and_commits_current_evidence(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as connection:
            start_evidence_work(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                evidence_kinds=[CADENCE_EVIDENCE_KIND],
            )
            resume_evidence_queue(connection)

        def analyze_without_lock(
                _path: Path,
                _kind: str,
                *,
                process_controller: object,
        ) -> dict[str, object]:
            writer = sqlite3.connect(self.config.paths.db_path, timeout=0.1)
            try:
                writer.execute("BEGIN IMMEDIATE")
                writer.commit()
            finally:
                writer.close()
            return json.loads(self._cadence_summary_json())

        processed = process_evidence_queue_once(
            config_path=self.config.paths.config_path,
            deps=self._deps(analyze_without_lock),
        )

        with open_db(self.config.paths.db_path) as connection:
            states = load_library_item_evidence_states(connection, item_id)
            item = connection.execute(
                select(library_items.c.cadence_summary_json).where(library_items.c.id == item_id)
            ).scalar_one()
            summary = evidence_queue_summary(connection)
        self.assertTrue(processed)
        self.assertEqual(states[CADENCE_EVIDENCE_KIND]["state"], EVIDENCE_STATE_CURRENT)
        self.assertEqual(states[CADENCE_EVIDENCE_KIND]["attempt_count"], 0)
        self.assertEqual(item, self._cadence_summary_json())
        self.assertEqual(summary["status"], "completed")

    def test_source_identity_change_discards_completed_analysis(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as connection:
            start_evidence_work(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                evidence_kinds=[CADENCE_EVIDENCE_KIND],
            )
            resume_evidence_queue(connection)

        def change_catalog_source_identity(
                _path: Path,
                _kind: str,
                *,
                process_controller: object,
        ) -> dict[str, object]:
            with open_db(self.config.paths.db_path) as connection:
                connection.execute(
                    update(library_items)
                    .where(library_items.c.id == item_id)
                    .values(content_version_fingerprint="changed-after-claim")
                )
            return json.loads(self._cadence_summary_json())

        processed = process_evidence_queue_once(
            config_path=self.config.paths.config_path,
            deps=self._deps(change_catalog_source_identity),
        )

        with open_db(self.config.paths.db_path) as connection:
            state = load_library_item_evidence_states(connection, item_id)[CADENCE_EVIDENCE_KIND]
            canonical_json = connection.execute(
                select(library_items.c.cadence_summary_json).where(library_items.c.id == item_id)
            ).scalar_one()
        self.assertTrue(processed)
        self.assertIsNone(canonical_json)
        self.assertEqual(state["work_status"], "failed")
        self.assertIn("Source changed", state["last_error"])

    def test_unavailable_source_does_not_consume_attempt(self) -> None:
        item_id, source_path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        source_path.unlink()
        source_path.parent.rmdir()
        self.media_root.rmdir()
        with open_db(self.config.paths.db_path) as connection:
            start_evidence_work(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                evidence_kinds=[CADENCE_EVIDENCE_KIND],
            )
            resume_evidence_queue(connection)

        processed = process_evidence_queue_once(
            config_path=self.config.paths.config_path,
            deps=self._deps(Mock(side_effect=AssertionError("unexpected media analysis"))),
        )

        with open_db(self.config.paths.db_path) as connection:
            state = load_library_item_evidence_states(connection, item_id)[CADENCE_EVIDENCE_KIND]
        self.assertTrue(processed)
        self.assertEqual(state["work_status"], "waiting_source")
        self.assertEqual(state["attempt_count"], 0)

    def test_missing_file_in_available_root_fails_without_retry_loop(self) -> None:
        item_id, source_path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        source_path.unlink()
        with open_db(self.config.paths.db_path) as connection:
            start_evidence_work(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                evidence_kinds=[CADENCE_EVIDENCE_KIND],
            )
            resume_evidence_queue(connection)
        analyze_mock = Mock(side_effect=AssertionError("unexpected media analysis"))

        processed = process_evidence_queue_once(
            config_path=self.config.paths.config_path,
            deps=self._deps(analyze_mock),
        )

        with open_db(self.config.paths.db_path) as connection:
            state = load_library_item_evidence_states(connection, item_id)[CADENCE_EVIDENCE_KIND]
        self.assertTrue(processed)
        analyze_mock.assert_not_called()
        self.assertEqual(state["work_status"], "failed")
        self.assertEqual(state["attempt_count"], 0)

    def test_failures_back_off_then_become_terminal(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as connection:
            start_evidence_work(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                evidence_kinds=[CADENCE_EVIDENCE_KIND],
            )
            resume_evidence_queue(connection)
        deps = self._deps(Mock(side_effect=RuntimeError("fixture failure")), max_attempts=2)

        process_evidence_queue_once(config_path=self.config.paths.config_path, deps=deps)
        with open_db(self.config.paths.db_path) as connection:
            first = load_library_item_evidence_states(connection, item_id)[CADENCE_EVIDENCE_KIND]
            connection.execute(
                update(library_item_evidence_state)
                .where(
                    library_item_evidence_state.c.library_item_id == item_id,
                    library_item_evidence_state.c.evidence_kind == CADENCE_EVIDENCE_KIND,
                )
                .values(retry_not_before="2000-01-01T00:00:00+00:00")
            )
        process_evidence_queue_once(config_path=self.config.paths.config_path, deps=deps)

        with open_db(self.config.paths.db_path) as connection:
            second = load_library_item_evidence_states(connection, item_id)[CADENCE_EVIDENCE_KIND]
            summary = evidence_queue_summary(connection)
        self.assertEqual(first["work_status"], "retry_wait")
        self.assertEqual(first["attempt_count"], 1)
        self.assertEqual(second["work_status"], "failed")
        self.assertEqual(second["attempt_count"], 2)
        self.assertEqual(summary["status"], "completed_with_errors")

    def test_video_timeout_retries_in_software_but_audio_timeout_does_not(self) -> None:
        for index, phase in enumerate(("hardware", "software", "audio"), 1):
            with self.subTest(phase=phase):
                item_id, _path = self._insert_item(index, cadence_summary_json=None, media_fingerprint_json=None)
                runner = Mock()
                runner.tool_lineage.return_value = {"ffmpeg_version": "fixture"}
                metadata_text = "frame:0 pts:0\nlavfi.signalstats.YAVG=24"
                video = subprocess.CompletedProcess([], 0, metadata_text, metadata_text)
                runner.run.side_effect = [
                    *([subprocess.CompletedProcess([], 1, "", "combined audio unavailable"), video] if phase == "audio" else []),
                    subprocess.TimeoutExpired([], 1),
                ]
                timed_out = analyze_media_fingerprint(
                    Path("fixture.mkv"), video_stream={"codec_name": "h264", "pix_fmt": "yuv420p"},
                    audio_streams=[{"channels": 2}], duration_seconds=1200, max_frames=3,
                    hardware_decoding=phase != "software", command_runner=runner,
                )
                analyzer = Mock(side_effect=[timed_out, json.loads(self._fingerprint_summary_json())])
                with open_db(self.config.paths.db_path) as connection:
                    start_evidence_work(connection, self.config, f"tv/show/item-{index}.mkv",
                                        evidence_kinds=[MEDIA_FINGERPRINT_EVIDENCE_KIND])
                    resume_evidence_queue(connection)
                deps = self._deps(analyzer)
                process_evidence_queue_once(config_path=self.config.paths.config_path, deps=deps)
                with open_db(self.config.paths.db_path) as connection:
                    connection.execute(update(library_item_evidence_state).where(
                        library_item_evidence_state.c.library_item_id == item_id,
                    ).values(retry_not_before="2000-01-01T00:00:00+00:00"))
                process_evidence_queue_once(config_path=self.config.paths.config_path, deps=deps)

                self.assertEqual(analyzer.call_count, 2)
                self.assertNotIn("hardware_decoding", analyzer.call_args_list[0].kwargs)
                self.assertEqual(analyzer.call_args.kwargs.get("hardware_decoding", True), phase == "audio")

    def test_cancel_terminates_active_claim_and_restores_attempt(self) -> None:
        item_id, _path = self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as connection:
            start_evidence_work(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                evidence_kinds=[CADENCE_EVIDENCE_KIND],
            )
            resume_evidence_queue(connection)
        analyzer_started = threading.Event()

        def cancellable_analyzer(
                _path: Path,
                _kind: str,
                *,
                process_controller: object,
        ) -> dict[str, object]:
            analyzer_started.set()
            while True:
                process_controller.throw_if_cancelled()
                time.sleep(0.005)

        worker = threading.Thread(
            target=process_evidence_queue_once,
            kwargs={
                "config_path": self.config.paths.config_path,
                "deps": self._deps(cancellable_analyzer, heartbeat_seconds=0.01),
            },
        )
        worker.start()
        self.assertTrue(analyzer_started.wait(timeout=2.0))
        with open_db(self.config.paths.db_path) as connection:
            cancel_evidence_queue(connection)
        worker.join(timeout=2.0)

        with open_db(self.config.paths.db_path) as connection:
            state = load_library_item_evidence_states(connection, item_id)[CADENCE_EVIDENCE_KIND]
            summary = evidence_queue_summary(connection)
        self.assertFalse(worker.is_alive())
        self.assertEqual(state["work_status"], "cancelled")
        self.assertEqual(state["attempt_count"], 0)
        self.assertEqual(summary["status"], "cancelled")

    def test_cancel_requested_batch_cannot_be_resumed(self) -> None:
        self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with open_db(self.config.paths.db_path) as connection:
            start_evidence_work(
                connection,
                self.config,
                "tv/show/item-1.mkv",
                evidence_kinds=[CADENCE_EVIDENCE_KIND],
            )
            resume_evidence_queue(connection)
        with open_db(self.config.paths.db_path) as connection:
            claim = claim_next_evidence_work(connection, worker_id="worker-a", lease_seconds=30)
        self.assertIsNotNone(claim)
        with open_db(self.config.paths.db_path) as connection:
            cancelling = cancel_evidence_queue(connection)
            resumed = resume_evidence_queue(connection)

        self.assertEqual(cancelling["status"], "cancel_requested")
        self.assertEqual(resumed["status"], "cancel_requested")
        self.assertTrue(resumed["cancel_requested"])

    def test_cli_starts_paused_batch_and_runs_without_outer_db_transaction(self) -> None:
        self._insert_item(1, cadence_summary_json=None, media_fingerprint_json=None)
        with patch("mediaforce.cli.load_config", return_value=self.config), patch(
            "mediaforce.cli.purge_transient_artifacts"
        ), patch("builtins.print") as print_line:
            exit_code = cli_main([
                "--config",
                str(self.config.paths.config_path),
                "evidence",
                "start",
                "tv/show/item-1.mkv",
                "--kind",
                CADENCE_EVIDENCE_KIND,
                "--limit",
                "1",
            ])
        payload = json.loads(str(print_line.call_args.args[0]))

        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["status"], "paused")
        self.assertEqual(payload["item_count"], 1)

        worker_summary = {"status": "paused", "processed_count": 0, "stop_reason": "blocked"}
        with patch("mediaforce.cli.load_config", return_value=self.config), patch(
            "mediaforce.cli.purge_transient_artifacts"
        ), patch(
            "mediaforce.cli.run_evidence_queue_until_blocked",
            return_value=worker_summary,
        ) as run_worker, patch(
            "mediaforce.cli.open_db",
            side_effect=AssertionError("run command must not hold an outer database transaction"),
        ), patch("builtins.print"):
            exit_code = cli_main([
                "--config",
                str(self.config.paths.config_path),
                "evidence",
                "run",
                "--max-items",
                "1",
            ])

        self.assertEqual(exit_code, 0)
        run_worker.assert_called_once_with(
            config_path=self.config.paths.config_path,
            config=self.config,
            deps=ANY,
            max_work_items=1,
            max_seconds=None,
        )
        self.assertIs(run_worker.call_args.kwargs["deps"].evidence_host_rows, _schedule_aware_evidence_host_rows)

    @staticmethod
    def _signal_idle_units(empty: threading.Event) -> Callable[..., int]:
        lock = threading.Lock()
        empty_calls = 0
        actual_process = process_evidence_queue_once

        def process(**kwargs: Any) -> int:
            nonlocal empty_calls
            count = actual_process(**kwargs)
            if not count:
                with lock:
                    empty_calls += 1
                    if empty_calls >= MAX_CONCURRENT_EVIDENCE_FILES - 1:
                        empty.set()
            return count

        return process

    def _queue_unpaused_analysis(self, item_ids: Iterable[int]) -> None:
        with open_db(self.config.paths.db_path) as connection:
            for item_id in item_ids:
                for kind in (CADENCE_EVIDENCE_KIND, MEDIA_FINGERPRINT_EVIDENCE_KIND):
                    queue_decision_evidence_work(connection, self.config, "tv", library_item_ids=[item_id],
                        evidence_kind=kind, work_reason="manual_check", require_measurement=True,
                        priority=EVIDENCE_WORK_PRIORITY_REPRESENTATIVE)
            resume_evidence_queue(connection)

    def test_animation_probe_runs_once_per_changed_title_through_the_evidence_queue(self) -> None:
        from mediaforce.core.db_tables import animation_sorts, series_metadata
        from mediaforce.library.animation_probe import ANIMATION_PROBE
        from mediaforce.library.content_kinds import current_animation_title, queue_animation_probes, retry_animation_probe

        self.config.raw.update(video={}, audio={}, subtitle={}, planning={})
        for number, show in [(1, "Toons"), (2, "Toons"), (3, "Drama")]:
            item_id, _ = self._insert_item(number, cadence_summary_json=None, media_fingerprint_json=None)
            with open_db(self.config.paths.db_path) as connection:
                connection.execute(library_items.update().where(library_items.c.id == item_id).values(
                    rel_path=f"tv/{show}/Season 1/E{number}.mkv", parent_dir=f"tv/{show}/Season 1"))
        with open_db(self.config.paths.db_path) as connection:
            for show, genre in (("Toons", "Animation"), ("Drama", "Drama")):
                connection.execute(series_metadata.insert().values(series_prefix=f"tv/{show}", tmdb_genres_json=json.dumps([genre]), updated_at="now"))
            self.assertEqual(queue_animation_probes(connection, self.config), 1)
            self.assertEqual(queue_animation_probes(connection, self.config), 0)
        analyzer = Mock(side_effect=[ValueError("The frame timing could not be measured."), {"size_limited": True}])
        deps = replace(self._deps(analyzer), evidence_host_rows=lambda _: [])
        self.assertEqual(process_evidence_queue_once(config_path=self.config.paths.config_path, config=self.config, deps=deps), 1)
        with open_db(self.config.paths.db_path) as connection:
            row = connection.execute(select(animation_sorts)).one()
            title = current_animation_title(connection, row.title, self.config.library_type_map)
            assert title is not None
            self.assertFalse(title.measured)
            self.assertIsNone(title.error)
            queued = library_item_evidence_state.c.evidence_kind == ANIMATION_PROBE
            state = connection.execute(select(library_item_evidence_state).where(queued)).one()
            self.assertEqual(state.work_status, "retry_wait")
            self.assertIsNotNone(state.retry_not_before)
            connection.execute(update(library_item_evidence_state).where(queued).values(retry_not_before="2000-01-01"))
        self.assertEqual(process_evidence_queue_once(config_path=self.config.paths.config_path, config=self.config, deps=deps), 1)
        with open_db(self.config.paths.db_path) as connection:
            title = current_animation_title(connection, row.title, self.config.library_type_map)
            assert title is not None
            self.assertEqual(title.look, "live_action")
            self.assertTrue(title.size_limited)
            self.assertIsNone(title.median_score)
            self.assertEqual(queue_animation_probes(connection, self.config), 0)
            connection.execute(library_items.update().where(library_items.c.id == row.item_id).values(content_version_fingerprint="new-source"))
            self.assertEqual(queue_animation_probes(connection, self.config), 1)
            self.assertIsNone(connection.execute(select(animation_sorts.c.median_score)).scalar_one())
            connection.execute(library_item_evidence_state.update().where(
                library_item_evidence_state.c.library_item_id == row.item_id,
                library_item_evidence_state.c.evidence_kind == ANIMATION_PROBE,
            ).values(work_status="failed", last_error="The video could not be read."))
            self.assertTrue(retry_animation_probe(connection, self.config, row.title, "new-source"))
        self.assertEqual(analyzer.call_count, 2)

    def _insert_item(
            self,
            index: int,
            *,
            cadence_summary_json: str | None,
            media_fingerprint_json: str | None,
    ) -> tuple[int, Path]:
        source_path = self.media_root / "show" / f"item-{index}.mkv"
        source_path.parent.mkdir(parents=True, exist_ok=True)
        source_path.write_bytes(f"fixture-{index}".encode())
        stat_result = source_path.stat()
        content_fingerprint = content_version_fingerprint(source_path, stat_result)
        now = "2026-07-19T12:00:00+00:00"
        with open_db(self.config.paths.db_path) as connection:
            result = connection.execute(
                library_items.insert().values(
                    source_path=str(source_path),
                    rel_path=f"tv/show/item-{index}.mkv",
                    media_root="tv",
                    parent_dir="tv/show",
                    file_name=f"item-{index}.mkv",
                    container=".mkv",
                    size_bytes=stat_result.st_size,
                    mtime_ns=stat_result.st_mtime_ns,
                    fingerprint=file_fingerprint(source_path, stat_result, 60.0),
                    duration_seconds=60.0,
                    video_codec="h264",
                    audio_track_count=1,
                    subtitle_track_count=0,
                    english_audio_count=1,
                    english_subtitle_count=0,
                    audio_summary_json="[]",
                    subtitle_summary_json="[]",
                    cadence_summary_json=cadence_summary_json,
                    media_fingerprint_json=media_fingerprint_json,
                    content_version_changed_at=now,
                    content_version_fingerprint=content_fingerprint,
                    status="discovered",
                    priority_score=0,
                    last_scan_id="fixture",
                    discovered_at=now,
                    last_seen_at=now,
                    updated_at=now,
                )
            )
            item_id = int(result.inserted_primary_key[0])
            rebuild_library_item_evidence_states(connection, library_item_ids=[item_id])
        return item_id, source_path

    def _deps(
            self,
            analyzer: object,
            *,
            max_attempts: int = 3,
            heartbeat_seconds: float = 0.05,
    ) -> EvidenceWorkerDeps:
        return EvidenceWorkerDeps(
            load_config=lambda _path: self.config,
            analyze_evidence=analyzer,
            read_probe=Mock(return_value={}),
            logger=Mock(),
            lease_seconds=EVIDENCE_JOB_LEASE_SECONDS,
            heartbeat_seconds=heartbeat_seconds,
            retry_base_delay_seconds=1,
            retry_max_delay_seconds=2,
            max_attempts=max_attempts,
            source_retry_delay_seconds=1,
        )

    @staticmethod
    def _cadence_summary_json() -> str:
        return json.dumps(
            analyze_cadence(
                Path("unused.mkv"),
                video_stream={
                    "field_order": "progressive",
                    "avg_frame_rate": "24/1",
                    "r_frame_rate": "24/1",
                    "time_base": "1/1000",
                },
                duration_seconds=60.0,
            ),
            separators=(",", ":"),
            sort_keys=True,
        )

    @classmethod
    def _blocked_cadence_summary_json(cls) -> str:
        """A fully measured cadence summary that the classifier itself blocks as mixed."""
        measured = json.loads(cls._cadence_summary_json())
        measured["probe"]["idet_required"] = True
        measured["analysis"].update({
            "progressive_frames": 300,
            "tff_frames": 303,
            "bff_frames": 0,
            "undetermined_frames": 0,
            "sampled_frames": 603,
            "measured_range_count": 3,
            "coverage": 1.0,
            "ranges": [
                {
                    "start_seconds": float(start),
                    "end_seconds": float(start) + 8.0,
                    "frame_limit": 201,
                    "sampled_frames": 201,
                    "status": "measured",
                }
                for start in (10, 20, 30)
            ],
        })
        return json.dumps(reclassify_cadence_summary(measured), separators=(",", ":"), sort_keys=True)

    @staticmethod
    def _fingerprint_summary_json() -> str:
        return json.dumps(
            {
                "schema_version": 1,
                "analysis": {
                    "sampled_frames": 120,
                    "coverage": 1.0,
                    "ranges": [],
                    "aggregate": {"dark_frame_fraction": 0.05},
                    "audio_probe": {"track_count": 0},
                    "tool": {
                        "name": "mediaforce.media_fingerprint",
                        "version": "1",
                        "ffmpeg_version": "ffmpeg fixture",
                    },
                },
                "decision": {"status": "measured"},
            },
            separators=(",", ":"),
            sort_keys=True,
        )


if __name__ == "__main__":
    unittest.main()
