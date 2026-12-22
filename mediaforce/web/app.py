import argparse
import faulthandler
import json
import logging
import os
import signal
import socket
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterator, Mapping
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache, partial
from pathlib import Path
from time import monotonic, time as wall_time
from typing import Any, cast

import uvicorn
from uvicorn.main import STARTUP_FAILURE
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import case, func, or_
from sqlalchemy import literal_column
from sqlalchemy import select

from mediaforce.core.audio_presets import AUDIO_PRESETS, SPEECH_GENRE_SETTING
from mediaforce.advising.routing import advisor_routing_from_config
from mediaforce.tuning.calibration_jobs import load_job, \
    sample_failures_in_a_row
from mediaforce.tuning.quality_observations import backfill_quality_search_observations
from mediaforce.core.config import DEFAULT_CONFIG_PATH, MediaforceConfig, base_config_digest, load_config, \
    load_runtime_settings, migrate_config_state, set_runtime_folder_audio_preset, update_runtime_settings, \
    update_runtime_folder_policy_values
from mediaforce.library.audio_preset_runtime import show_audio_preset_payload, \
    tv_show_prefix
from mediaforce.encoding.automatic_publish import publish_checked_files_once
from mediaforce.core.db import DBClient, open_db, open_readonly_db
from mediaforce.core.db_tables import season_redos
from mediaforce.core.db_tables import calibration_jobs as calibration_jobs_table
from mediaforce.core.db_tables import encode_jobs
from mediaforce.core.db_tables import library_items
from mediaforce.core.db_tables import staged_artifacts
from mediaforce.encoding.encode_queue import DISPLAY_ENCODE_JOB_KINDS, \
    clear_terminal_encode_jobs_for_prefix, \
    ensure_queue_state, load_active_encode_job_for_prefix, repair_persisted_encode_job_hosts, \
    save_encode_job, unfinished_breakdown_groups, unfinished_breakdown_summary, unfinished_items_summary
from mediaforce.execution import (
    promote_manifest_items,
    resolve_stream_budget_ledger,
    validate_manifest_items,
)
from mediaforce.library.calculation_reuse import LibraryCalculations, reuse_library_calculation
from mediaforce.library.evidence_worker import default_evidence_worker_deps
from mediaforce.library.folder_profiles import inspect_prefix
from mediaforce.library.background_work import ensure_background_work_state
from mediaforce.library.evidence_queue import ensure_evidence_queue_state
from mediaforce.library.media_scopes import catalog_media_names, file_name_snapshot, media_group_scope_for_rel_path, resolve_media_scope, resolve_media_scopes
from mediaforce.library.movie_library import load_movie_library_payload
from mediaforce.library.other_library import load_other_library_payload, other_group_scope_for_rel_path, other_scope_action_blocker
from mediaforce.library.other_profiles import OTHER_FOLDER_SCOPE_MAX_ITEMS
from mediaforce.library.representatives import load_representative_selection, \
    public_representative_item
from mediaforce.library.candidate_selection import CandidateDecision, MotionHolds, candidate_hold_deadline, encode_candidate_decisions, project_candidates, \
    scope_lifecycle_payload_from_decisions
from mediaforce.library.motion_holds import read_motion_holds
from mediaforce.hosts.types import HostSetupResult
from mediaforce.encoding.plain_failure import plain_failure_summary
from mediaforce.remote import (
    learn_controller_smb_mounts,
    prepare_remote_host_with_password,
    reset_remote_host_trust,
)
from mediaforce.ops import engine_runtime
from mediaforce.core.media_storage import probe_detail_file, watch_detail_file
from mediaforce.state_cleanup import purge_transient_artifacts
from mediaforce.tuning.tuning_memory import (
    record_tuning_session,
    record_visual_approval_artifact,
)
from mediaforce.tuning.compression_intent import compression_intent_options
from mediaforce.tuning.size_goals import guided_size_goal_options, operator_intent_from_policy, tallest_picture
from mediaforce.tuning.target_provenance import exact_item_target_provenance_blocker, target_size_provenance
from mediaforce.core.type_defs import float_value, int_value, object_dict, object_list
from mediaforce.web.routes.app_summary import AppSummaryRead, directory_inputs, file_inputs, register_app_summary_routes
from mediaforce.web.routes import register_app_window_routes, \
    register_compression_settings_routes, register_computer_settings_routes, register_dashboard_routes, \
    register_folder_routes, register_host_routes, register_library_settings_routes, \
    register_metadata_settings_routes, register_queue_routes, register_settings_routes
from mediaforce.web.routes.releases import register_release_routes
from mediaforce.web.routes.posters import register_poster_routes
from mediaforce.library import service_keys
from mediaforce.library.metadata_sync import cached_poster, metadata_configuration_status, metadata_connection_states
from mediaforce.tuning.samples import SAMPLE_REMAKE_LIMIT, SamplePreparations, SampleStartWait, approve_sample, make_sample, sample_facts, \
    prepare_waiting_samples, samples_to_remake, start_compressing, with_first_sample_question
from mediaforce.web.runtime.app_window import (
    app_window_payload, catalog_title_cards, catalog_title_facts, library_file_sample_cards, library_questions,
    sample_remake_state, space_saved_facts, tv_title_facts,
)
from mediaforce.ops.release_work import ReleaseWorkSnapshot, release_work_payload
from mediaforce.library.title_choice import set_title_choice
from mediaforce.encoding.redo_actions import cartoon_redo_approval, keep_unavailable_redo, stop_redo_season
from mediaforce.encoding.archive_cleanup import BackupDeletion, archive_root_for_cleanup
from mediaforce.tuning.kind_approvals import approve_kind_action, \
    CARTOON, choose_kind_size, selected_cartoon_size, background_queue_blocker, choose_kind_picture_height, kind_snapshot, kinds_payload, migrate_kind_approvals, next_kind_season, next_approved_season, record_kind_attempt, sample_approval_kind, stop_kind_approval
from mediaforce.advising.folder_ai_tuning import FolderAiTuneDeps, folder_ai_tune_action, folder_ai_tune_confirm_action
from mediaforce.encoding.completed_runtime import list_completed_folders, record_deleted_original_backups
from mediaforce.encoding.folder_actions import (
    promote_folder_outputs_action,
    queue_folder_encode_action,
    save_profile_action,
    validate_folder_outputs_action,
)
from mediaforce.encoding.queue_actions import pause_encode_queue_action, resume_encode_queue_action, stop_running_file_action
from mediaforce.hosts.host_runtime import (
    ensure_encode_host_ready,
    host_config_for_key,
)
from mediaforce.library.folder_cards import FolderCard
from mediaforce.tuning.folder_tuning_helpers import (
    load_json_object,
    proposal_alignment_issue,
    proposal_signal_copy,
    recent_tuning_sessions,
)
from mediaforce.encoding.archive_cleanup import archive_cleanup_summary, clear_archive_cleanup_action
from mediaforce.web.runtime.dashboard_payloads import (
    deployment_queue_payload,
    folder_status_payload,
)
from mediaforce.encoding.folder_actions import ActionPayload, production_action_blocker
from mediaforce.library.folder_cards import list_folder_cards
from mediaforce.library.page_state import PageStateSources, SAMPLE_WAITING_STATUSES, card_page_states, folder_page_state
from mediaforce.library.workflow_state import encode_job_attention_counts
from mediaforce.tuning.calibration_runtime import reconcile_pending_review_samples
from mediaforce.core.runtime_lock import (
    MediaforceRuntimeBusyError,
    exclusive_mediaforce_runtime_lock,
    reserve_mediaforce_database_identity,
)
from mediaforce.web.routes.queues import (
    CHILD_RECOVERY_APPLY_PATH, CHILD_RECOVERY_PREVIEW_PATH, register_child_recovery_routes, register_size_decision_routes,
)
from mediaforce.encoding.child_recovery import apply_child_recovery, preview_child_recovery
from mediaforce.encoding.size_exception import decide_size_exception
from mediaforce.encoding.size_search_retry import retry_changed_size_searches
from mediaforce.encoding.size_held import decide_size_held_file, remake_staged_files
from mediaforce.encoding.folder_actions import child_recovery_approval, child_recovery_candidate_evidence
from mediaforce.tuning.production_approval import approved_output_sizes, effective_production_approval, \
    production_approval_contract, production_approval_identity, production_calibration
from mediaforce.library.ambiguous_motion import accept_ambiguous_motion_action
from mediaforce.library.motion_keep import keep_motion_held_originals
from mediaforce.encoding.put_back import reconcile_unfinished_put_backs
from mediaforce.encoding.put_back_actions import put_original_back_action
from mediaforce.encoding.production_holds import HOLD_REFUSED, MODE_OLDER_SEASONS as HOLD_MODE_OLDER_SEASONS, \
    MODE_SEASON_OVERRIDE as HOLD_MODE_SEASON_OVERRIDE, ClearedHoldGroup, join_cleared_held_files
from mediaforce.library.item_facts import item_payload, player_source
from mediaforce.encoding.encode_runtime import release_host_cooldowns, sync_encode_job_parent
from mediaforce.hosts.host_recovery import retry_host_connection
from mediaforce.hosts.controller_storage_recovery import (
    controller_storage_admission,
    controller_storage_admission_issue,
    controller_storage_recovery_snapshot,
)
from mediaforce.encoding.encode_runtime import prepare_terminal_encode_job_for_requeue as runtime_prepare_terminal_encode_job_for_requeue
from mediaforce.tuning.folder_tuning_advice import matching_request_history as runtime_matching_request_history, \
    operator_requested_experiment as runtime_operator_requested_experiment
from mediaforce.tuning.folder_tuning_helpers import size_budget_sample_analysis
from mediaforce.ops.job_runtime import calibration_notice_deadline
from mediaforce.ops.operator_work import BoundedEvidenceRunner
from mediaforce.ops.settings_runtime import (
    SettingsValidationError,
    build_runtime_media_settings as _build_runtime_media_settings,
    build_runtime_video_settings as _build_runtime_video_settings,
    compression_settings_facts as _compression_settings_facts_runtime,
    computer_section_settings as _computer_section_settings,
    computer_settings_facts as _computer_settings_facts_runtime,
    library_key_references as _library_key_references,
    library_section_rows as _library_section_rows,
    library_settings_facts as _library_settings_facts_runtime,
    merge_runtime_settings_payload as _merge_runtime_settings_payload,
    without_plex_library_roots as _without_plex_library_roots,
    cleared_plex_path_keys as _cleared_plex_path_keys,
    build_runtime_metadata_settings as _build_runtime_metadata_settings,
    metadata_settings_facts as _metadata_settings_facts_runtime,
    settings_catalog_refresh_hours_for_config as _settings_catalog_refresh_hours_runtime,
    settings_library_rows_for_config as _settings_library_rows_for_config_runtime,
    settings_remote_rows_for_config as _settings_remote_rows_for_config_runtime,
    settings_schedule_profile_rows_for_config as _settings_schedule_profile_rows_for_config,
    settings_section_revision as _settings_section_revision,
    settings_video_defaults_for_config as _settings_video_defaults_for_config,
    settings_transcode_root_value as _settings_transcode_root_value_runtime,
    runtime_source_roots as _runtime_source_roots,
    runtime_library_signature as _runtime_library_signature,
    runtime_plex_paths as _runtime_plex_paths,
    bind_runtime_library_overrides as _bind_runtime_library_overrides,
)

LOGGER = logging.getLogger(__name__)


MIN_RECOMMENDED_SAVINGS_BYTES = 100 * 1024 * 1024
SETTINGS_SNAPSHOT_ATTEMPTS = 3
DETAIL_PROGRESS_INTERVAL = 5.0
@contextmanager
def _web_runtime_lock(
        config: MediaforceConfig,
        *,
        host: str | None,
        port: int | None,
) -> Iterator[None]:
    acquired = False
    try:
        with exclusive_mediaforce_runtime_lock(
            config,
            owner_payload=_lifespan_owner_payload(host=host, port=port),
        ):
            acquired = True
            faulthandler.register(signal.SIGUSR1)
            try:
                logging.getLogger("uvicorn.error").info("Python thread stacks available via SIGUSR1 for server PID %d.", os.getpid())
                yield
            finally:
                faulthandler.unregister(signal.SIGUSR1)
    except MediaforceRuntimeBusyError as exc:
        if not acquired:
            LOGGER.error("Mediaforce web startup blocked: %s", exc)
        raise


def create_app(
        config_path: Path | None = None,
        *,
        runtime_host: str | None = None,
        runtime_port: int | None = None,
) -> FastAPI:
    config = load_config(config_path or DEFAULT_CONFIG_PATH)
    advisor_routing = advisor_routing_from_config(config)
    cleanup_lock = threading.Lock()
    sample_preparations = SamplePreparations()
    backup_deletion = BackupDeletion()
    shutdown_event = threading.Event()
    evidence_runner = BoundedEvidenceRunner(
        config.paths.config_path,
        deps=replace(default_evidence_worker_deps(), evidence_host_rows=engine_runtime.evidence_host_rows),
        stop_event=shutdown_event,
    )
    review_dir = config.paths.review_dir

    @asynccontextmanager
    async def _app_lifespan(_app: FastAPI) -> AsyncIterator[None]:
        with _web_runtime_lock(
            config,
            host=runtime_host,
            port=runtime_port,
        ):
            startup_threads: list[threading.Thread] = []
            background_runtime: engine_runtime.BackgroundWorkerRuntime | None = None
            try:
                shutdown_event.clear()
                migrate_config_state(config)
                migrate_kind_approvals(config)
                try:
                    learned_mount_count = learn_controller_smb_mounts(config)
                    if learned_mount_count:
                        LOGGER.info("Learned %s controller SMB mount mappings.", learned_mount_count)
                except (OSError, ValueError):
                    LOGGER.exception("Controller SMB mount learning failed; private overrides remain available.")
                reserve_mediaforce_database_identity(
                    config,
                    create_if_missing=True,
                )
                review_dir.mkdir(parents=True, exist_ok=True)
                for thread in (
                    threading.Thread(
                        target=purge_transient_artifacts,
                        args=(config,),
                        kwargs={"force": True},
                        name="transient-cleanup",
                    ),
                    threading.Thread(
                        target=engine_runtime._refresh_metric_support,
                        name="metric-support-refresh",
                    ),
                ):
                    thread.start()
                    startup_threads.append(thread)
                with open_db(config.paths.db_path) as connection:
                    try:
                        backfill_result = backfill_quality_search_observations(
                            connection,
                            as_of=datetime.now(UTC),
                        )
                        connection.commit()
                        if backfill_result.inserted:
                            LOGGER.info(
                                "Backfilled %s accepted quality-search observations.",
                                backfill_result.inserted,
                            )
                    except Exception:
                        connection.rollback()
                        LOGGER.exception("Quality-search observation backfill failed; it will retry at next startup.")
                    repaired_host_rows = repair_persisted_encode_job_hosts(connection)
                    if repaired_host_rows:
                        LOGGER.warning("Repaired %s persisted encode job host payloads.", repaired_host_rows)
                    ensure_queue_state(connection, updated_at=engine_runtime._now_iso())
                    ensure_background_work_state(connection, updated_at=engine_runtime._now_iso())
                    ensure_evidence_queue_state(connection, updated_at=engine_runtime._now_iso())
                    repaired_scan_rows = engine_runtime._repair_stale_scan_runs(connection, config)
                    if repaired_scan_rows:
                        LOGGER.warning("Repaired %s interrupted scan runs.", repaired_scan_rows)
                    engine_runtime._recover_calibration_jobs(connection, config)
                    if reconcile_unfinished_put_backs(connection):
                        LOGGER.error("An interrupted put-back left files Mediaforce cannot place; see source_moves.")
                    resolved_review_rows = reconcile_pending_review_samples(
                        connection,
                        config,
                        load_calibration_state=engine_runtime._load_calibration_state,
                        review_gate=engine_runtime._review_gate,
                        updated_at=engine_runtime._now_iso(),
                    )
                    if resolved_review_rows:
                        LOGGER.info(
                            "Resolved %s stale calibration review rows during startup.",
                            resolved_review_rows,
                        )
                    engine_runtime._recover_encode_queue(connection, config)
                background_runtime = engine_runtime._start_background_workers(
                    config,
                    evidence_runner=evidence_runner,
                    held_files_sweep=_join_cleared_held_files,
                    kind_seasons_sweep=_queue_next_kind_season,
                    sample_remake_sweep=_remake_waiting_samples,
                    automatic_publish_sweep=lambda stop_event: publish_checked_files_once(
                        load_config(config.paths.config_path), load_calibration_state=engine_runtime._load_calibration_state,
                        remake_files=_remake_failed_checks, stop_event=stop_event,
                        remake_superseded=_remake_superseded_outputs,
                    ),
                )
                engine_runtime._safe_collect_host_statuses(config)
                yield
            finally:
                shutdown_event.set()
                for controller in engine_runtime._active_calibration_process_controllers():
                    controller.cancel()
                engine_runtime._cancel_encode_processes_for_shutdown()
                engine_runtime._cancel_active_scan_processes()
                if background_runtime is not None:
                    background_runtime.stop()
                    background_runtime.join()
                for controller in engine_runtime._active_calibration_process_controllers():
                    controller.cancel()
                engine_runtime._cancel_encode_processes_for_shutdown()
                engine_runtime._cancel_active_scan_processes()
                engine_runtime._wait_for_calibration_submissions()
                engine_runtime._wait_for_encode_queue_threads()
                engine_runtime._wait_for_scan_job_threads()
                evidence_runner.join()
                engine_runtime._wait_for_periodic_cleanup_threads()
                for thread in startup_threads:
                    thread.join()
                if background_runtime is not None:
                    background_runtime.release()
                await app_summary.finish()

    app = FastAPI(lifespan=_app_lifespan, openapi_url=None)
    app.mount(
        "/review-media",
        StaticFiles(directory=str(review_dir), check_dir=False),
        name="review_media",
    )

    @app.middleware("http")
    async def ensure_review_media_root(
            request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.url.path.startswith("/review-media/"):
            review_dir.mkdir(parents=True, exist_ok=True)
        return await call_next(request)

    app.state.config = config
    app.state.evidence_runner = evidence_runner
    library_calculations = LibraryCalculations()
    file_calculations = LibraryCalculations()
    movie_calculations = LibraryCalculations()
    other_calculations = LibraryCalculations()

    from mediaforce.ops.runtime_install import update_hold_reason

    @app.middleware("http")
    async def periodic_cleanup(
            request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        changes_state = request.method not in {"GET", "HEAD", "OPTIONS"}
        if changes_state:
            if reason := update_hold_reason(config.paths.db_path.parent, allow_during_drain=True):
                return JSONResponse({"ok": False, "message": reason}, status_code=409)
        if _request_triggers_periodic_cleanup(request.method, request.url.path):
            engine_runtime._run_periodic_cleanup(
                config,
                cleanup_lock,
                shutdown_event=shutdown_event,
            )
        try:
            return await call_next(request)
        finally:
            if changes_state:
                app_summary.invalidate(include_details=False)

    @app.middleware("http")
    async def log_failed_requests(
            request: Request, call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        try:
            response = await call_next(request)
        except Exception:
            LOGGER.error("HTTP 500 %s %s", request.method, request.url.path)
            raise
        if response.status_code >= 400:
            level = logging.ERROR if response.status_code >= 500 else logging.WARNING
            LOGGER.log(level, "HTTP %s %s %s", response.status_code, request.method, request.url.path)
        return response

    def _dashboard_scan_job_payload() -> dict[str, Any] | None:
        with open_db(config.paths.db_path) as connection:
            return engine_runtime._load_scan_status(connection, config, prefix=None)

    def _movie_library(
            connection: DBClient, *, summary: bool = False, decisions: list[CandidateDecision] | None = None, motion: MotionHolds | None = None,
            window_config: MediaforceConfig | None = None,
    ) -> dict[str, Any]:
        library_config = window_config or app.state.config
        with movie_calculations.request(connection):
            movie_roots = {
                root
                for root, library_type in library_config.library_type_map.items()
                if library_type == "movie"
            }
            if not movie_roots:
                return load_movie_library_payload(
                    connection,
                    library_config,
                    include_details=True,
                    candidate_decisions=[],
                )
            if decisions is None:
                decisions = project_candidates(connection, library_config, prefixes=sorted(movie_roots))
            cards = _folder_cards_for_group(
                library_config,
                connection,
                folder_group=lambda rel_path: _movie_folder_group(
                    rel_path,
                    library_types=library_config.library_type_map,
                ),
                minimum_recommended_savings_bytes=None,
                media_roots=movie_roots,
                candidate_decisions=decisions,
                include_lifecycle=False,
                include_workflow_states=False,
            ) if not summary else []
            library = load_movie_library_payload(
                connection,
                library_config,
                include_details=True,
                metrics_by_prefix={card.prefix: asdict(card) for card in cards},
                catalog_destinations=True,
                include_estimates=not summary,
                motion_holds=motion,
                candidate_decisions=decisions,
            )
            library["titles"] = catalog_title_cards(connection, library_config, _page_state_sources(), library["titles"])
            return library

    def _other_library(
            connection: DBClient, *, summary: bool = False, decisions: list[CandidateDecision] | None = None, motion: MotionHolds | None = None,
            window_config: MediaforceConfig | None = None,
    ) -> dict[str, Any]:
        library_config = window_config or app.state.config
        with other_calculations.request(connection):
            other_roots = {
                root
                for root, library_type in library_config.library_type_map.items()
                if library_type == "other"
            }
            if not other_roots:
                return load_other_library_payload(
                    connection,
                    library_config,
                    include_details=True,
                    candidate_decisions=[],
                )
            if decisions is None:
                structure = load_other_library_payload(
                    connection,
                    library_config,
                    include_details=False,
                )
                work_unit_prefixes = [
                    str(unit.get("prefix") or "")
                    for unit in structure["work_units"]
                    if str(unit.get("prefix") or "")
                    and int(unit.get("item_count") or 0) <= OTHER_FOLDER_SCOPE_MAX_ITEMS
                ]
                work_unit_prefixes = [scope.prefix for scope in resolve_media_scopes(
                    connection, work_unit_prefixes, library_types=library_config.library_type_map, omit_ambiguous=True,
                )]
                decisions = (
                    project_candidates(connection, library_config, prefixes=work_unit_prefixes)
                    if work_unit_prefixes
                    else []
                )
            cards = _folder_cards_for_group(
                library_config,
                connection,
                folder_group=lambda rel_path: (
                    scope.group_tuple()
                    if (scope := other_group_scope_for_rel_path(rel_path, library_config)) is not None
                    else None
                ),
                minimum_recommended_savings_bytes=None,
                media_roots=other_roots,
                candidate_decisions=decisions,
                restrict_to_candidate_items=True,
                include_lifecycle=False,
                include_workflow_states=False,
            ) if not summary else []
            library = load_other_library_payload(
                connection,
                library_config,
                include_details=True,
                metrics_by_prefix={card.prefix: asdict(card) for card in cards},
                motion_holds=motion,
                candidate_decisions=decisions,
            )
            library["work_units"] = catalog_title_cards(connection, library_config, _page_state_sources(), library["work_units"])
            return library

    def _folder_status_payload(normalized_prefix: str, snapshot: MediaforceConfig, now: datetime) -> dict[str, Any]:
        return folder_status_payload(
            snapshot,
            normalized_prefix,
            probe_path=probe_detail_file,
            now=now,
            load_exact_job_state=engine_runtime._load_job_state,
            load_overlapping_job_state=engine_runtime._load_overlapping_job_state,
            load_retryable_sample_job_state=engine_runtime._load_retryable_sample_job_state,
            load_scan_status=engine_runtime._load_scan_status,
            load_active_encode_job_for_prefix=load_active_encode_job_for_prefix,
            page_state=lambda connection, prefix, workflow, staged_integrity, lifecycle: folder_page_state(
                connection,
                snapshot,
                prefix,
                workflow,
                _page_state_sources(),
                staged_integrity=staged_integrity,
                lifecycle=lifecycle,
            ),
        )

    def _saved_library_context() -> dict[str, Any]:
        """What the settings builders compare a submitted library list against."""
        media = config.media
        return {
            "existing_library_types": {
                key: str(definition.get("type") or "")
                for key, definition in config.library_definition_map.items()
            },
            "existing_libraries": {
                str(item.get("key") or ""): dict(item)
                for item in media.get("libraries", [])
                if isinstance(item, dict) and str(item.get("key") or "").strip()
            } if isinstance(media.get("libraries"), list) else {},
            "existing_library_paths": {
                str(key): str(path)
                for key, path in media.get("source_roots", {}).items()
            } if isinstance(media.get("source_roots"), dict) else {},
        }

    def _section_revision(runtime_settings: dict[str, Any], section: str) -> str:
        """The stored `section` revision over these runtime settings and the base TOML config as it is now."""
        return _settings_section_revision(
            runtime_settings, section, base_config_digest=base_config_digest(config.paths.config_path),
        )

    def _apply_settings_payload(
            payload: dict[str, Any],
            *,
            section: str | None = None,
            revision: str | None = None,
            cleared_plex_roots: Collection[str] = (),
    ) -> None:
        """Merge only the given runtime settings keys, then reload and rescan when the library changed.

        With a `section` and its `revision`, the merge happens only if that stored section is still that revision
        when the runtime settings lock is held; otherwise nothing is written. `cleared_plex_roots` names libraries
        whose kept Plex path is removed from `metadata.plex.library_roots` in the same write.
        """
        nonlocal config
        changed_type_roots = {
            str(definition.get("key") or ""): str(
                config.library_definition_map[str(definition.get("key") or "")].get("type") or ""
            )
            for definition in payload.get("media", {}).get("libraries", [])
            if isinstance(definition, dict)
            and str(definition.get("key") or "") in config.library_definition_map
            and str(config.library_definition_map[str(definition.get("key") or "")].get("type") or "")
            != str(definition.get("type") or "")
        }
        catalog_refresh_needed = False

        def _apply_runtime_settings(existing_runtime_settings: dict[str, Any]) -> dict[str, Any]:
            nonlocal catalog_refresh_needed
            if section is not None and _section_revision(existing_runtime_settings, section) != revision:
                raise SettingsValidationError("Settings changed since they were loaded.", "settings_changed")
            merged_runtime_settings = _merge_runtime_settings_payload(
                existing_runtime_settings, payload,
                schedule_defaults=object_list(object_dict(config.raw.get("encode_queue")).get("schedule_profiles")),
            )
            merged_runtime_settings = _without_plex_library_roots(merged_runtime_settings, cleared_plex_roots)
            merged_runtime_settings = _bind_runtime_library_overrides(merged_runtime_settings, changed_type_roots)
            catalog_refresh_needed = (
                _runtime_source_roots(existing_runtime_settings) != _runtime_source_roots(merged_runtime_settings)
                or _runtime_library_signature(existing_runtime_settings)
                != _runtime_library_signature(merged_runtime_settings)
                or _runtime_plex_paths(existing_runtime_settings) != _runtime_plex_paths(merged_runtime_settings)
                or object_dict(existing_runtime_settings.get("metadata"))
                != object_dict(merged_runtime_settings.get("metadata"))
            )
            return merged_runtime_settings

        update_runtime_settings(config.paths.runtime_settings_path, _apply_runtime_settings)
        config = load_config(config.paths.config_path)
        app.state.config = config
        if catalog_refresh_needed:
            with open_db(config.paths.db_path) as connection:
                engine_runtime._maybe_schedule_scan(connection, config, prefix=None, force=True)
        engine_runtime._refresh_host_status_cache(config, requested=True)

    def _settings_snapshot(section: str) -> tuple[MediaforceConfig, str]:
        """Loaded settings and the stored `section` revision, both from one stored state.

        The cached config may lag the runtime settings file, so the settings come from a fresh load that the
        section's revision did not change across; a file that keeps changing is refused as `settings_changed`.
        """
        runtime_settings_path = config.paths.runtime_settings_path
        for _attempt in range(SETTINGS_SNAPSHOT_ATTEMPTS):
            revision = _section_revision(load_runtime_settings(runtime_settings_path), section)
            snapshot = load_config(config.paths.config_path)
            if _section_revision(load_runtime_settings(runtime_settings_path), section) == revision:
                return snapshot, revision
        raise SettingsValidationError("Settings kept changing while they were read.", "settings_changed")

    def _library_settings_facts() -> dict[str, Any]:
        """The Libraries tab's fields and revision, both from one stored state."""
        snapshot, revision = _settings_snapshot("library")
        return _library_settings_facts_runtime(
            libraries=_settings_library_rows_for_config_runtime(snapshot, min_rows=0),
            transcode_root=_settings_transcode_root_value_runtime(snapshot),
            catalog_refresh_hours=_settings_catalog_refresh_hours_runtime(snapshot),
            revision=revision,
        )

    def _save_library_settings_action(
            *,
            libraries: list[dict[str, Any]],
            working_folder: str,
            catalog_refresh_hours: Any,
            revision: str,
    ) -> dict[str, Any]:
        """Save the Libraries tab alone; computers, schedules, size defaults and metadata stay as saved.

        The one exception is a cleared Plex path: that library's kept root in the Plex settings goes too, as on the
        website, so the library really uses its own folder again. Every other kept root stays.

        The tab sends the revision it loaded. The payload is built from freshly loaded settings and written only if
        the stored library section is still that revision under the lock, so a save never overwrites a change made
        elsewhere, and type changes are confirmed and bound against the types actually saved.
        """
        nonlocal config
        config = load_config(config.paths.config_path)
        app.state.config = config
        saved_rows = _settings_library_rows_for_config_runtime(config, min_rows=0)
        media, _plex_library_roots = _build_runtime_media_settings(
            libraries=_library_section_rows(libraries, saved_rows, _library_key_references(config.raw)),
            transcode_root=working_folder,
            catalog_refresh_hours=catalog_refresh_hours,
            **_saved_library_context(),
        )
        _apply_settings_payload(
            {"media": media},
            section="library",
            revision=revision,
            cleared_plex_roots=_cleared_plex_path_keys(libraries, saved_rows),
        )
        try:
            settings: dict[str, Any] | None = _library_settings_facts()
        except SettingsValidationError:
            settings = None
        return {"ok": True, "settings": settings}

    def _computer_settings_facts() -> dict[str, Any]:
        """The Computers tab's computers, work schedules and revision, all from one stored state."""
        snapshot, revision = _settings_snapshot("computers")
        return _computer_settings_facts_runtime(
            remote_rows=_settings_remote_rows_for_config_runtime(snapshot, min_rows=0),
            schedule_rows=_settings_schedule_profile_rows_for_config(snapshot, min_rows=0),
            libraries=[dict(definition) for definition in snapshot.library_definitions],
            revision=revision,
        )

    def _save_computer_settings_action(
            *,
            computers: list[dict[str, Any]],
            schedules: list[dict[str, Any]],
            revision: str,
    ) -> dict[str, Any]:
        """Save the Computers tab alone; libraries, size defaults and metadata stay as saved.

        Like the Libraries tab, the payload is built from freshly loaded settings and written only if the stored
        computers and schedules are still the revision the tab loaded, checked under the runtime settings lock.
        """
        nonlocal config
        config = load_config(config.paths.config_path)
        app.state.config = config
        raw = config.raw
        encode_queue = object_dict(raw.get("encode_queue"))
        scheduler = encode_queue.get("scheduler")
        if not isinstance(scheduler, dict):
            scheduler = object_dict(raw.get("heavy_queue")).get("scheduler")
        source_roots = object_dict(object_dict(raw.get("media")).get("source_roots"))
        payload = _computer_section_settings(
            computers=computers,
            schedules=schedules,
            saved_hosts=[dict(host) for host in config.remote_hosts if isinstance(host, dict)],
            saved_schedule_keys=[
                str(row["key"]) for row in _settings_schedule_profile_rows_for_config(config, min_rows=0)
            ],
            encode_queue_scheduler=scheduler if isinstance(scheduler, dict) else None,
            known_library_keys={str(key) for key in source_roots},
        )
        _apply_settings_payload(payload, section="computers", revision=revision)
        try:
            settings: dict[str, Any] | None = _computer_settings_facts()
        except SettingsValidationError:
            settings = None
        return {"ok": True, "settings": settings}

    def _key_store() -> service_keys.KeyStore:
        return service_keys.system_key_store(config.paths.db_path.parent)

    def _metadata_settings_facts() -> dict[str, Any]:
        """The Plex and TMDB tab's connections and revision, both from one stored state."""
        snapshot, revision = _settings_snapshot("metadata")
        return _metadata_settings_facts_runtime(
            status=metadata_configuration_status(snapshot, _key_store()), revision=revision,
        )

    def _metadata_connections() -> dict[str, str]:
        snapshot, _revision = _settings_snapshot("metadata")
        return metadata_connection_states(snapshot, _key_store())

    def _save_service_key_action(service: str, key: str) -> dict[str, Any]:
        """Keep a Plex or TMDB key in the Keychain; the answer says only that it is set, never the key."""
        if service not in service_keys.SERVICE_KEY_ENVIRONMENT:
            raise SettingsValidationError("Choose a service from Settings.", "service_unknown")
        if not service_keys.is_valid_service_key(key):
            raise SettingsValidationError("Paste the whole key.", "key_invalid")
        try:
            _key_store().write(service, key)
        except service_keys.ServiceKeyNotSaved:
            raise SettingsValidationError("The key could not be kept in the Keychain.", "key_not_saved") from None
        return {"ok": True, "settings": _metadata_settings_facts()}

    def _save_metadata_settings_action(
            *,
            plex: dict[str, Any],
            tmdb: dict[str, Any],
            addresses: dict[str, Any],
            revision: str,
    ) -> dict[str, Any]:
        """Save the Plex and TMDB tab alone; libraries, computers, schedules and size defaults stay as saved.

        Like the other tabs, the payload is built from freshly loaded settings and written only if the stored
        metadata section is still the revision the tab loaded, checked under the runtime settings lock.
        """
        nonlocal config
        config = load_config(config.paths.config_path)
        app.state.config = config
        payload = _build_runtime_metadata_settings(plex=plex, tmdb=tmdb, saved=config.metadata, addresses=addresses)
        _apply_settings_payload(payload, section="metadata", revision=revision)
        try:
            settings: dict[str, Any] | None = _metadata_settings_facts()
        except SettingsValidationError:
            settings = None
        return {"ok": True, "settings": settings}

    def _compression_settings_facts() -> dict[str, Any]:
        """The Compression tab's defaults and revision, both from one stored state."""
        snapshot, revision = _settings_snapshot("compression")
        return _compression_settings_facts_runtime(
            video_defaults=_settings_video_defaults_for_config(snapshot), revision=revision,
        )

    def _save_compression_settings_action(*, edits: dict[str, Any], revision: str) -> dict[str, Any]:
        """Save the Compression tab alone; libraries, computers, schedules and metadata stay as saved.

        Like the other tabs, the payload is built from freshly loaded settings and written only if the stored
        compression defaults are still the revision the tab loaded, checked under the runtime settings lock.
        """
        nonlocal config
        config = load_config(config.paths.config_path)
        app.state.config = config
        payload = _build_runtime_video_settings(edits=edits, saved=_settings_video_defaults_for_config(config))
        _apply_settings_payload(payload, section="compression", revision=revision)
        try:
            settings: dict[str, Any] | None = _compression_settings_facts()
        except SettingsValidationError:
            settings = None
        return {"ok": True, "settings": settings}

    def _library_type_preview_action(key: str, library_type: str) -> dict[str, Any]:
        definition = config.library_definition_map.get(key)
        if definition is None:
            raise ValueError("Unknown library root.")
        current_type = str(definition.get("type") or "other")
        supported_types = {"tv", "movie", "spatial", "other"}
        if library_type not in supported_types:
            raise ValueError("Unsupported library type.")
        with open_db(config.paths.db_path) as connection:
            item_count = int(
                connection.execute(
                    select(func.count()).select_from(library_items).where(library_items.c.media_root == key)
                ).scalar_one()
            )
        return {
            "ok": True,
            "preview": {
                "key": key,
                "from_type": current_type,
                "to_type": library_type,
                "item_count": item_count,
                "requires_rescan": current_type != library_type,
                "clears_saved_profiles": current_type != library_type,
                "acknowledgement": f"{key}:{current_type}->{library_type}",
            },
        }

    def _prepare_host_action(host_key: str, remote_password: str | None = None) -> dict[str, Any]:
        nonlocal config
        result = prepare_remote_host_with_password(config, host_key, password=remote_password or None)
        if result.ok:
            _release_ready_host_cooldowns(host_key)
        return _host_action_result(result)

    def _release_ready_host_cooldowns(host_key: str) -> None:
        """A computer that just passed Prepare or Start takes work again instead of waiting out its cooldown."""
        host = host_config_for_key(config, host_key)
        if not host:
            return
        # The computer's own key and address name it; the requested name may be a label another computer uses.
        identity = {name: host[name] for name in ("key", "host") if str(host.get(name) or "").strip()}
        with open_db(config.paths.db_path) as connection:
            released = release_host_cooldowns(connection, identity)
        if released:
            LOGGER.info("Released %s encode job cooldown(s) for %s after a successful readiness check.", released, host_key)

    def _start_host_action(host_key: str) -> dict[str, Any]:
        nonlocal config
        host = host_config_for_key(config, host_key)
        if not host:
            return _host_action_result(HostSetupResult(ok=False, message="Remote host is no longer configured"))
        try:
            started = ensure_encode_host_ready(
                config,
                host,
                lifecycle_command_timeout_seconds=engine_runtime.HOST_LIFECYCLE_COMMAND_TIMEOUT_SECONDS,
                lifecycle_poll_seconds=engine_runtime.HOST_LIFECYCLE_POLL_SECONDS,
            )
        except RuntimeError as exc:
            return _host_action_result(HostSetupResult(ok=False, message=str(exc)))
        label = str(host.get("label") or host.get("host") or host_key).strip() or host_key
        if started:
            message = f"{label} accepted the start command and is reachable now."
        else:
            message = f"{label} is reachable now."
        _release_ready_host_cooldowns(host_key)
        return _host_action_result(HostSetupResult(ok=True, message=message))

    def _retry_host_connection_action(host_key: str) -> dict[str, Any]:
        ok, message = retry_host_connection(config, host_key)
        if ok:
            _release_ready_host_cooldowns(host_key)
        return {"ok": ok, "message": message, "kind": "success" if ok else "error"}

    def _reset_host_trust_action(host_key: str) -> dict[str, Any]:
        nonlocal config
        result = reset_remote_host_trust(config, host_key)
        return _host_action_result(result)

    def _host_action_result(result: HostSetupResult) -> dict[str, Any]:
        nonlocal config
        config = load_config(config.paths.config_path)
        app.state.config = config
        engine_runtime._refresh_host_status_cache(config, requested=True)
        notice = result.message if not result.detail else f"{result.message} Details: {result.detail}"
        return {"ok": result.ok, "message": notice, "kind": "success" if result.ok else "error"}

    def _hosts_payload(compact: int = 0) -> dict[str, Any]:
        with open_db(config.paths.db_path) as connection:
            hosts = engine_runtime._cached_computers(connection, config)
        return {
            "compact": bool(compact),
            "hosts": hosts,
            "controller_storage": controller_storage_recovery_snapshot(config),
            "controller_storage_admission": controller_storage_admission(config),
        }

    from mediaforce.ops.runtime_install import bundle_build, bundled_app_path
    running_build = bundle_build(bundled_app_path())

    def _release_work_snapshot() -> ReleaseWorkSnapshot:
        snapshot = release_work_payload(config.paths.db_path)
        # An update checks that this answer comes from the exact build and database it started.
        snapshot["server"] = {"build": running_build, "database": str(config.paths.db_path.resolve())}
        return snapshot

    register_release_routes(app, work_snapshot=_release_work_snapshot)

    from mediaforce.library.original_registration import confirmation_directory, list_original_previews
    from mediaforce.hosts.host_recovery import host_absence_state, host_recovery_snapshot
    from mediaforce.hosts.host_status import host_status_inputs

    def _host_inputs(*, include_last_answer: bool = False) -> object:
        return (
            host_status_inputs(config),
            file_inputs(config.paths.config_path),
            tuple(sorted((key, record.get("status"), record.get("reason"),
                          record.get("first_failure_at"), record.get("last_check_at") if include_last_answer else None, host_absence_state(record))
                         for key, record in host_recovery_snapshot(config)["hosts"].items())),
            _summary_storage_inputs(),
        )

    def _library_file_inputs(snapshot: MediaforceConfig) -> object:
        state = snapshot.paths.web_state_dir
        return (
            file_inputs(snapshot.paths.config_path),
            file_inputs(snapshot.paths.runtime_settings_path),
            directory_inputs(confirmation_directory(), ".json", ".dismissed"),
            directory_inputs(state / "kinds", ".json"),
            directory_inputs(state, ".json", exclude=(".job.json",)),
            file_inputs(snapshot.paths.review_dir),
        )

    def _library_inputs() -> object:
        return _library_file_inputs(config), tuple(sorted(sample_start_waits.items()))

    def _summary_inputs() -> object:
        return _host_inputs(), _library_inputs(), directory_inputs(config.paths.web_state_dir / "original-previews", ".json")

    library_exclusions = {"library_item_evidence_state", "background_work_state", "evidence_queue_state"}
    kinds_lock = threading.Lock()

    @contextmanager
    def _app_kind_snapshot(connection: DBClient, snapshot: MediaforceConfig) -> Iterator[object]:
        inputs = snapshot.raw, snapshot.paths, _kind_inputs(connection), app_summary.reconciled_at
        with ExitStack() as stack:
            with kinds_lock:
                stack.enter_context(kind_snapshot(connection, snapshot, engine_runtime._load_calibration_state, inputs=inputs))
            yield inputs

    def _kind_inputs(connection: DBClient) -> object:
        return library_calculations.committed_inputs(connection, exclude=library_exclusions | {
            "summary_encode_jobs", "encode_queue_state", "production_holds", "season_redos",
        }), _library_inputs()

    def _kind_facts(connection: DBClient, snapshot: MediaforceConfig, inputs: object) -> dict[str, Any]:
        with kinds_lock:
            return reuse_library_calculation(
                connection, "app_kinds", (), inputs,
                lambda: kinds_payload(connection, snapshot, load_calibration_state=engine_runtime._load_calibration_state),
                copy_result=lambda result: {**result, "kinds": _sample_start_status(result["kinds"])},
            )

    def _summary_storage_inputs() -> object:
        storage = controller_storage_recovery_snapshot(config)
        return (
            storage.get("state_error"),
            tuple((mount["mount_point"], mount["status"], mount.get("last_failure_kind")) for mount in storage["mounts"]),
            controller_storage_admission_issue(config, None),
        )

    def _catalog_title_rows(
            connection: DBClient, window_config: MediaforceConfig, decisions: list[CandidateDecision], motion: MotionHolds,
    ) -> list[dict[str, Any]]:
        movies = _movie_library(connection, summary=True, decisions=[d for d in decisions if d.media_domain == "movie"],
                                motion=motion, window_config=window_config)
        other = _other_library(connection, summary=True, decisions=[d for d in decisions if d.media_domain == "other"],
                               motion=motion, window_config=window_config)
        return movies["titles"] + other["work_units"]

    def _remaking_samples(connection: DBClient, cards: list[Mapping[str, Any]]) -> list[str]:
        return samples_to_remake(cards, lambda prefix: sample_failures_in_a_row(connection, prefix, limit=SAMPLE_REMAKE_LIMIT),
                                 start_waits=sample_start_waits)

    def _catalog_sample_status(connection: DBClient, cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
        retrying = set(_remaking_samples(connection, cards))
        for card in cards:
            if card["prefix"] in retrying:
                card["page_state"] = sample_remake_state()
        return cards

    def _savings_facts() -> dict[str, Any]:
        snapshot = _fresh_app_config()
        with open_readonly_db(snapshot.paths.db_path) as connection, library_calculations.request(connection):
            return space_saved_facts(connection, snapshot.library_type_map, datetime.now(UTC))

    def _window_facts(*, library: bool = False) -> dict[str, Any]:
        snapshot = _fresh_app_config()
        observed_at = datetime.now(UTC)
        with (open_readonly_db(snapshot.paths.db_path) as connection, library_calculations.request(connection),
              file_name_snapshot(connection, snapshot.library_type_map), _app_kind_snapshot(connection, snapshot) as kind_inputs):
            deadlines: list[datetime] = []
            cards = _list_library_detail_cards(snapshot, connection, window_summary=True, deadlines=deadlines, now=observed_at)
            payload = app_window_payload(
                connection,
                production_roots=snapshot.source_root_map.keys(),
                library_types=snapshot.library_type_map,
                season_cards=[asdict(card) for card in cards],
                library_questions=partial(library_questions, connection, snapshot, file_calculations, partial(_catalog_title_rows, connection, snapshot)),
                file_sample_cards=partial(library_file_sample_cards, connection, snapshot, _page_state_sources()),
                sample_retries=partial(_remaking_samples, connection),
                computers=[] if library else _app_computer_rows(connection, snapshot, observed_at, include_windows=False),
                controller_storage={} if library else controller_storage_recovery_snapshot(snapshot),
                storage_admits_work=not library and controller_storage_admission_issue(snapshot, None) is None,
                observed_at=observed_at,
                kinds=_kind_facts(connection, snapshot, kind_inputs)["kinds"],
                library=library,
            )
            if isinstance(previous_deadline := payload.get("valid_until"), str):
                deadlines.append(datetime.fromisoformat(previous_deadline))
            payload["valid_until"] = _library_deadline(connection, observed_at, deadlines)
            if not library:
                payload["work"]["needs_genre_sound_decision"] = snapshot.needs_genre_sound_decision
                payload["original_previews"] = list_original_previews(snapshot, snapshot=connection)
            return payload

    def _library_deadline(connection: DBClient, now: datetime, deadlines: list[datetime]) -> str | None:
        progress = calibration_jobs_table.c.progress_json
        retry_at = case((func.json_valid(progress), func.json_extract(progress, "$.retry_not_before")))
        deadline = connection.scalar(select(func.min(func.unixepoch(retry_at))).where(
            calibration_jobs_table.c.status.in_(SAMPLE_WAITING_STATUSES), func.unixepoch(retry_at) > now.timestamp(),
        ))
        if isinstance(deadline, int):
            deadlines.append(datetime.fromtimestamp(deadline, UTC))
        return min(deadlines).isoformat() if deadlines else None

    def _library_titles(kind: str) -> dict[str, Any]:
        snapshot = _fresh_app_config()
        with (open_readonly_db(snapshot.paths.db_path) as connection, library_calculations.request(connection),
              _app_kind_snapshot(connection, snapshot)):
            now = datetime.now(UTC)
            deadlines: list[datetime] = []
            if kind == "tv":
                cards = [asdict(card) for card in _list_library_detail_cards(snapshot, connection, deadlines=deadlines, now=now)]
                facts = tv_title_facts(connection, library_types=snapshot.library_type_map, season_cards=cards,
                                       remaking_samples=_remaking_samples(connection, cards))
            else:
                catalog = _movie_library(connection, window_config=snapshot) if kind == "movies" else _other_library(connection, window_config=snapshot)
                titles = catalog["titles" if kind == "movies" else "work_units"]
                facts = catalog_title_facts(_catalog_sample_status(connection, titles), truncated=bool(catalog.get("catalog_truncated")))
            return {**facts, "valid_until": _library_deadline(connection, now, deadlines)}

    register_dashboard_routes(
        app,
        dashboard_payload=lambda: deployment_queue_payload(config, load_scan_status=engine_runtime._load_scan_status),
        dashboard_scan_job_payload=_dashboard_scan_job_payload,
    )
    register_settings_routes(
        app,
        library_type_preview_action=_library_type_preview_action,
        archive_cleanup_payload=lambda transcode_root: _cleanup_preview(config, transcode_root),
        clear_archive_cleanup_action=lambda transcode_root=None: _clear_archive_cleanup_action(transcode_root),
    )
    register_library_settings_routes(
        app,
        library_settings_facts=_library_settings_facts,
        save_library_settings_action=_save_library_settings_action,
    )
    register_computer_settings_routes(
        app,
        computer_settings_facts=_computer_settings_facts,
        save_computer_settings_action=_save_computer_settings_action,
    )
    register_metadata_settings_routes(
        app,
        metadata_settings_facts=_metadata_settings_facts,
        save_metadata_settings_action=_save_metadata_settings_action,
        metadata_connections=_metadata_connections,
        save_service_key_action=_save_service_key_action,
    )
    register_compression_settings_routes(
        app,
        compression_settings_facts=_compression_settings_facts,
        save_compression_settings_action=_save_compression_settings_action,
    )

    def _title_poster(title_prefix: str) -> Path | None:
        with open_db(config.paths.db_path) as connection:
            return cached_poster(connection, config.paths.poster_dir, title_prefix)

    register_poster_routes(app, title_poster=_title_poster)
    register_host_routes(
        app,
        hosts_payload=_hosts_payload,
        start_host_action=_start_host_action,
        prepare_host_action=_prepare_host_action,
        reset_host_trust_action=_reset_host_trust_action,
        retry_host_connection_action=_retry_host_connection_action,
    )

    def _sample_inputs_for_folder(normalized_prefix: str, snapshot: MediaforceConfig, now: datetime) -> dict[str, Any] | None:
        with open_readonly_db(snapshot.paths.db_path) as connection:
            media_scope = resolve_media_scope(connection, normalized_prefix, library_types=snapshot.library_type_map)
            media_scope = media_scope.for_display(catalog_media_names(connection, snapshot.library_type_map))
            summary = inspect_prefix(connection, snapshot, normalized_prefix)
            if not summary.get("item_count"):
                return None
            representative_selection = load_representative_selection(connection, snapshot, normalized_prefix)
            if representative_selection is None:
                return None
            sample_item = representative_selection.primary_item()
            advice_state = engine_runtime._load_advice_state(snapshot, normalized_prefix)
            pending_proposal_raw = engine_runtime._load_pending_proposal(snapshot, normalized_prefix)
            calibration = engine_runtime._load_calibration_state(snapshot, normalized_prefix)
            if calibration and calibration.get("job_id"):
                # The sample's job leaves the page payload an hour after it finishes, so the
                # saved sample carries its own finish time for ordering against other work.
                calibration_sample_job = load_job(connection, str(calibration["job_id"]))
                if calibration_sample_job is not None:
                    calibration["sample_finished_at"] = calibration_sample_job.get("finished_at")
            resolved_policy = object_dict(sample_item.get("resolved_policy"))
            lifecycle_decisions = (
                project_candidates(connection, snapshot, prefixes=[normalized_prefix], now=now)
                if media_scope.domain == "movie" or media_scope.kind == "tv_series"
                else encode_candidate_decisions(connection, snapshot, prefixes=[normalized_prefix], now=now)
            )
            motion_holds = read_motion_holds(connection, lifecycle_decisions)
            lifecycle = (
                scope_lifecycle_payload_from_decisions(normalized_prefix, lifecycle_decisions, motion_holds)
                if media_scope.domain == "tv"
                else None
            )
        policy = _folder_display_policy(
            sample_item=sample_item,
            calibration=calibration,
            pending_proposal=pending_proposal_raw,
            summary=summary,
        )
        size_target_analysis = size_budget_sample_analysis(
            operator_request=object_dict(object_dict(advice_state).get("operator_request")) or None,
            calibration_payload=object_dict(calibration),
        )
        video_policy = object_dict(policy.get("video"))
        item_runtime_seconds = float_value(sample_item.get("duration_seconds")) or None
        persisted_policy_default = {} if calibration or pending_proposal_raw else snapshot.video
        operator_intent = operator_intent_from_policy(
            video_policy,
            default_video_policy=persisted_policy_default,
            audio_policy=object_dict(policy.get("audio")),
            subtitle_policy=object_dict(policy.get("subtitle")),
        )
        resolved_operator_intent = operator_intent.to_payload(item_runtime_seconds=item_runtime_seconds)
        budget_item: dict[str, Any] = {
            **sample_item,
            "resolved_policy": policy,
            "output_container": snapshot.output_container,
            "target_size_provenance": target_size_provenance(
                source_config=snapshot,
                rel_path=str(sample_item.get("rel_path") or normalized_prefix),
                effective_policy=policy,
                duration_seconds=item_runtime_seconds,
            ),
        }
        if media_scope.match == "exact_item":
            with open_db(snapshot.paths.db_path) as connection:
                target_provenance_blocker = exact_item_target_provenance_blocker(connection, budget_item)
            if target_provenance_blocker is not None:
                budget_item["target_size_provenance"]["blocker"] = target_provenance_blocker.to_payload()
        stream_budget = resolve_stream_budget_ledger(
            budget_item,
            default_video_policy=snapshot.video,
            output_container=snapshot.output_container,
            resolved_size_goal=operator_intent.size_goal.resolve(item_runtime_seconds),
            prefer_persisted=False,
        )
        budget_item["stream_budget_ledger"] = stream_budget.to_payload()
        resolved_operator_intent["size_goal"] = stream_budget.size_goal
        size_goal_options = guided_size_goal_options(
            video_policy,
            item_runtime_seconds=item_runtime_seconds,
            default_video_policy=persisted_policy_default,
            audio_policy=object_dict(policy.get("audio")),
            subtitle_policy=object_dict(policy.get("subtitle")),
            normalized_track_extra_bytes=int_value(stream_budget.size_goal.get("normalized_track_extra_bytes")),
            requested_budget_bytes=int_value(object_dict(size_target_analysis).get("budget_bytes")),
            fallback_size_policy=object_dict(resolved_policy.get("video")) or snapshot.video,
        )
        return {
            "prefix": normalized_prefix,
            "media_scope": media_scope.to_payload(),
            "summary": summary,
            "sample_item": public_representative_item(sample_item),
            "policy": policy,
            "calibration": calibration,
            "size_target_analysis": size_target_analysis,
            "resolved_operator_intent": resolved_operator_intent,
            "compression_intent_options": compression_intent_options(operator_intent.compression_intent),
            "size_goal_options": size_goal_options,
            "tallest_picture": tallest_picture(snapshot.video),
            "stream_budget_ledger": stream_budget.to_payload(),
            "encode_candidate_count": sum(motion_holds.queueable(decision) for decision in lifecycle_decisions),
            "lifecycle": lifecycle,
            "hold_deadline": candidate_hold_deadline(lifecycle_decisions),
        }

    def _record_deleted_original_backups(removed_paths: list[Path]) -> None:
        with open_db(config.paths.db_path) as connection:
            record_deleted_original_backups(
                connection,
                removed_paths,
                folder_group=lambda rel_path: _folder_group(
                    rel_path,
                    library_types=config.library_type_map,
                ),
            )

    def _clear_archive_cleanup_action(transcode_root: str | None) -> dict[str, Any]:
        removed_paths: list[Path] = []
        try:
            return clear_archive_cleanup_action(
                config,
                transcode_root=transcode_root,
                on_removed=removed_paths.append,
                progress=backup_deletion,
            )
        finally:
            _record_deleted_original_backups(removed_paths)

    def _recent_tuning_sessions(connection: DBClient, prefix: str, limit: int = 8) -> list[dict[str, Any]]:
        return recent_tuning_sessions(connection, prefix, load_json_object_fn=_load_json_object, limit=limit)

    def _proposal_signal_copy(
            note: str,
            operator_request: dict[str, Any] | None,
            has_calibration: bool,
            request_disposition: str | None = None,
    ) -> str:
        return proposal_signal_copy(note, operator_request, has_calibration, request_disposition)

    def _load_json_object(raw: str) -> dict[str, Any]:
        return load_json_object(raw)

    def _proposal_alignment_issue(
            *,
            operator_request: dict[str, Any] | None,
            request_disposition: str | None,
            current_policy: dict[str, Any],
            preview_policy: dict[str, Any],
            allow_measured_size_quality_tradeoff: bool = False,
            allow_measured_size_quality_increase: bool = False,
    ) -> str | None:
        return proposal_alignment_issue(
            operator_request=operator_request,
            request_disposition=request_disposition,
            current_policy=current_policy,
            preview_policy=preview_policy,
            allow_measured_size_quality_tradeoff=allow_measured_size_quality_tradeoff,
            allow_measured_size_quality_increase=allow_measured_size_quality_increase,
        )

    def _operator_requested_experiment_for_config(
            note: str,
            sample_item: dict[str, Any] | None = None,
            *,
            parsed_note: dict[str, Any] | None = None,
            current_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        return runtime_operator_requested_experiment(
            note,
            sample_item,
            parsed_note=parsed_note,
            current_policy=current_policy,
            advisor_routing=advisor_routing,
        )

    def _folder_ai_tune_deps() -> FolderAiTuneDeps:
        return FolderAiTuneDeps(
            resolve_sample_host=engine_runtime._resolve_sample_host,
            load_job_state=engine_runtime._load_job_state,
            load_retryable_sample_job_state=engine_runtime._load_retryable_sample_job_state,
            load_latest_failed_sample_job_state=engine_runtime._load_latest_failed_sample_job_state,
            sample_item=engine_runtime._sample_item,
            operator_requested_experiment=_operator_requested_experiment_for_config,
            load_calibration_state=engine_runtime._load_calibration_state,
            load_boundary_calibration_state=engine_runtime._load_calibration_state_for_boundary,
            recent_tuning_sessions=_recent_tuning_sessions,
            matching_request_history=runtime_matching_request_history,
            metric_support=engine_runtime._metric_support,
            maybe_seed_baseline_policy=engine_runtime._maybe_seed_baseline_policy,
            seed_advice_payload=engine_runtime._seed_advice_payload,
            proposal_alignment_issue=_proposal_alignment_issue,
            now_iso=engine_runtime._now_iso,
            proposal_signal_copy=_proposal_signal_copy,
            proposal_context_snapshot=engine_runtime._proposal_context_snapshot,
            save_pending_proposal=engine_runtime._save_pending_proposal,
            pending_proposal_public_view=engine_runtime._pending_proposal_public_view,
            build_tuning_runtime_toolbelt=engine_runtime._build_tuning_runtime_toolbelt,
            review_pack_dir=engine_runtime._review_pack_dir,
            remove_path_if_exists=engine_runtime._remove_path_if_exists,
            build_multimodal_review_pack=engine_runtime._build_multimodal_review_pack,
            multimodal_review_pack_public_view=engine_runtime._multimodal_review_pack_public_view,
            tuning_advice_payload=engine_runtime._tuning_advice_payload,
            load_pending_proposal=engine_runtime._load_pending_proposal,
            apply_policy_fragment=engine_runtime._apply_policy_fragment,
            load_advice_state=engine_runtime._load_advice_state,
            save_advice_state=engine_runtime._save_advice_state,
            advisor_routing=advisor_routing,
            save_job_state=engine_runtime._save_job_state,
            clear_pending_proposal=engine_runtime._clear_pending_proposal,
            record_tuning_session=record_tuning_session,
        )

    def _folder_ai_tune_action(
            normalized_prefix: str,
            note: str,
            host_key: str,
            operator_intent: dict[str, Any] | None = None,
            scope_membership_token: str = "",
    ) -> dict[str, Any]:
        blocker = production_action_blocker(config, normalized_prefix)
        if blocker is not None:
            return blocker
        blocker = _other_scope_action_blocker(normalized_prefix, scope_membership_token)
        if blocker is not None:
            return blocker
        return folder_ai_tune_action(
            config,
            _folder_ai_tune_deps(),
            normalized_prefix,
            note,
            host_key,
            operator_intent,
        )

    def _folder_ai_tune_confirm_action(
            normalized_prefix: str,
            proposal_id: str,
            scope_membership_token: str = "",
    ) -> dict[str, Any]:
        blocker = production_action_blocker(config, normalized_prefix)
        if blocker is not None:
            return blocker
        blocker = _other_scope_action_blocker(normalized_prefix, scope_membership_token)
        if blocker is not None:
            return blocker
        return folder_ai_tune_confirm_action(
            config,
            _folder_ai_tune_deps(),
            normalized_prefix,
            proposal_id,
        )

    def _queue_encode_action(
            normalized_prefix: str,
            notes: str,
            bypass_schedule: bool,
            override_policy_holds: bool = False,
            override_older_seasons: bool = False,
            older_seasons_confirmed: bool = False,
            scope_membership_token: str = "",
            only_library_item_ids: Collection[int] | None = None,
            expected_approval_contract: ActionPayload | None = None,
            season_redo: bool = False,
            admission_blocker: Callable[[DBClient, MediaforceConfig], ActionPayload | None] | None = None,
            release_hold: bool = False,
            size_search_job: str = "",
    ) -> ActionPayload:
        current_config = load_config(config.paths.config_path)
        return queue_folder_encode_action(
            current_config,
            normalized_prefix,
            notes,
            bypass_schedule,
            override_policy_holds,
            override_older_seasons=override_older_seasons,
            older_seasons_confirmed=older_seasons_confirmed,
            only_library_item_ids=only_library_item_ids,
            expected_approval_contract=expected_approval_contract,
            season_redo=season_redo,
            release_hold=release_hold,
            size_search_job=size_search_job,
            size_search_computers=engine_runtime._cached_computers,
            now_iso=engine_runtime._now_iso,
            load_job_state=engine_runtime._load_job_state,
            load_calibration_state=engine_runtime._load_calibration_state,
            review_gate=engine_runtime._review_gate,
            upsert_override=engine_runtime._upsert_override,
            load_active_encode_job_for_prefix_fn=load_active_encode_job_for_prefix,
            clear_terminal_encode_jobs_for_prefix_fn=clear_terminal_encode_jobs_for_prefix,
            prepare_terminal_encode_job_for_requeue_fn=lambda connection, job: runtime_prepare_terminal_encode_job_for_requeue(
                connection,
                job,
                deps=engine_runtime._encode_queue_runtime_deps(),
                config=current_config,
            ),
            save_encode_job=save_encode_job,
            load_advice_state=engine_runtime._load_advice_state_for_queue,
            load_latest_failed_target_size_job_state=engine_runtime._load_latest_failed_target_size_job_state,
            # Checked inside the queueing transaction, so nothing queued since the caller looked slips past it.
            validate_scope_action=lambda connection, prefix: (
                admission_blocker(connection, current_config) if admission_blocker is not None else None
            ) or other_scope_action_blocker(
                connection,
                current_config,
                prefix,
                membership_token=scope_membership_token,
            ),
        )

    def _held_files_current_approval(prefix: str) -> str | None:
        calibration = _current_remake_calibration(prefix)
        return production_approval_identity(calibration) if calibration is not None else None

    def _queue_held_files(group: ClearedHoldGroup) -> ActionPayload:
        try:
            return _queue_encode_action(
                group.prefix,
                "Joined production after its motion-pattern check cleared.",
                False,
                override_policy_holds=group.mode == HOLD_MODE_SEASON_OVERRIDE,
                override_older_seasons=group.mode == HOLD_MODE_OLDER_SEASONS,
                older_seasons_confirmed=group.mode == HOLD_MODE_OLDER_SEASONS,
                only_library_item_ids=group.library_item_ids,
                expected_approval_contract=_remake_current_approval(group.prefix),
            )
        except HTTPException as exc:
            return {"ok": False, "code": HOLD_REFUSED, "message": str(exc.detail)}

    def _join_cleared_held_files() -> None:
        for result in join_cleared_held_files(
                lambda: open_db(config.paths.db_path),
                current_approval=_held_files_current_approval,
                queue_held_files=_queue_held_files,
                now_iso=engine_runtime._now_iso,
        ):
            if result.get("ok"):
                LOGGER.info("Held files joining production: %s", result.get("message") or result.get("code"))

        retry_changed_size_searches(load_config(config.paths.config_path), _queue_changed_size_search, engine_runtime._load_calibration_state, engine_runtime._cached_computers)

    def _queue_changed_size_search(path: str, job_id: str) -> None:
        try:
            _queue_encode_action(path, "Measuring again after a change.", False, size_search_job=job_id)
        except HTTPException as exc:
            LOGGER.debug("Size search for %s waits: %s", path, exc.detail)

    sample_start_waits: dict[str, SampleStartWait] = {}

    def _retry_animation(prefix: str, source: str) -> bool:
        from mediaforce.library.content_kinds import retry_animation_probe
        from mediaforce.library.evidence_queue import EvidenceQueueConflict

        with open_db(config.paths.db_path) as connection:
            try:
                return retry_animation_probe(connection, config, prefix, source)
            except EvidenceQueueConflict:
                return False

    def _kinds_payload() -> dict[str, Any]:
        snapshot = _fresh_app_config()
        with (open_readonly_db(snapshot.paths.db_path) as connection, library_calculations.request(connection),
              _app_kind_snapshot(connection, snapshot) as inputs):
            return _kind_facts(connection, snapshot, inputs)

    def _sample_start_status(kinds: list[dict[str, Any]]) -> list[dict[str, Any]]:
        waits = sample_start_waits
        return [{**kind, "sample_status": waits[kind["kind"]].reason, "sample_start_prefix": waits[kind["kind"]].prefix}
                if kind["kind"] in waits and not kind.get("sample_season") and not kind.get("approval")
                and not (kind.get("settings") and not kind.get("one_time")) else kind for kind in kinds]

    def _queue_next_kind_season() -> None:
        # The season is chosen and its connection closed before queueing opens its own write transaction.
        with open_db(config.paths.db_path) as connection:
            chosen = next_kind_season(connection, config, load_calibration_state=engine_runtime._load_calibration_state, now=wall_time(),
                                      computers=engine_runtime._cached_computers(connection, config))
        if chosen is None:
            return
        season = chosen.season
        selected_files = chosen.files
        try:
            result = _queue_encode_action(
                season, "Queued under its current approval.", False,
                only_library_item_ids=selected_files,
                admission_blocker=lambda queue_connection, queue_config: background_queue_blocker(
                    queue_connection, queue_config, season, library_item_ids=selected_files,
                    computers=engine_runtime._cached_computers(queue_connection, queue_config),
                ),
            )
        except HTTPException as refusal:
            result = {"ok": False, "message": str(refusal.detail)}
        record_kind_attempt(config, chosen, result, at=wall_time())
        if result.get("ok"):
            LOGGER.info("Queued approved season %s", season)

    def _prepare_sample(
            folder: Mapping[str, Any], status: Mapping[str, Any], size: str | None = None,
            balance: str | None = None, keep_full_height: bool | None = None, *, group_size_mb: float | None = None,
    ) -> dict[str, Any]:
        result = sample_preparations.run(str(folder["prefix"]), lambda: make_sample(
            folder, status, size, balance, ai_tune=_folder_ai_tune_action, retry_saved=_folder_ai_tune_confirm_action,
            keep_full_height=keep_full_height, group_size_mb=group_size_mb,
        ))
        if result.get("ok"):
            LOGGER.info("Making the sample for %s", folder["prefix"])
        return result

    def _prepare_group_sample(kind: str, folder: Mapping[str, Any], status: Mapping[str, Any]) -> dict[str, Any]:
        if kind == CARTOON and effective_production_approval(config, str(folder["prefix"]), engine_runtime._load_calibration_state) is not None:
            return {"ok": False, "code": "approval_scope_changed"}
        return _prepare_sample(folder, status, group_size_mb=selected_cartoon_size(config) if kind == CARTOON else None)

    def _make_kind_sample(kind: str, prefix: str) -> dict[str, Any]:
        offered = {show["sample_season"] for entry in _kinds_payload()["kinds"] if entry["kind"] == kind and not entry["approval"]
                   for show in entry["shows"]}
        if not prefix or prefix not in offered:
            return {"ok": False, "code": "approval_scope_changed"}
        payloads = _season_payloads(prefix)
        if payloads is None:
            return {"ok": False, "code": "refused"}
        return _prepare_group_sample(kind, *payloads)

    def _remake_waiting_samples() -> None:
        nonlocal sample_start_waits
        with open_db(config.paths.db_path) as connection, library_calculations.request(connection), kind_snapshot(connection, config, engine_runtime._load_calibration_state):
            cards = [{"prefix": card.prefix, "page_state": card.page_state}
                     for card in _list_library_detail_cards(config, connection, window_summary=True)]
            catalog = _movie_library(connection, summary=True)["titles"] + _other_library(connection, summary=True)["work_units"]
            cards.extend(catalog)
            cards.extend(library_file_sample_cards(connection, config, _page_state_sources(), {card["prefix"] for card in catalog}))

        sample_start_waits = prepare_waiting_samples(cards, _kinds_payload()["kinds"], load_payloads=_season_payloads,
                                                     failed_in_a_row=_sample_failures_in_a_row, make=_prepare_sample, make_group=_prepare_group_sample, previous=sample_start_waits)

    def _sample_failures_in_a_row(season: str) -> int:
        with open_db(config.paths.db_path) as connection:
            return sample_failures_in_a_row(connection, season, limit=SAMPLE_REMAKE_LIMIT)

    def _queue_folder_encode_action(
            normalized_prefix: str,
            notes: str,
            bypass_schedule: bool,
            override_policy_holds: bool = False,
            scope_membership_token: str = "",
            release_hold: bool = False,
            size_search_job: str = "",
    ) -> ActionPayload:
        return _queue_encode_action(
            normalized_prefix,
            notes,
            bypass_schedule,
            override_policy_holds=override_policy_holds,
            scope_membership_token=scope_membership_token,
            release_hold=release_hold,
            size_search_job=size_search_job,
        )

    def _accept_ambiguous_motion_action(normalized_prefix: str, library_item_ids: list[int], reconsider_kept: bool) -> ActionPayload:
        blocker = production_action_blocker(config, normalized_prefix)
        if blocker is not None:
            return blocker
        return accept_ambiguous_motion_action(
            config, normalized_prefix, library_item_ids=library_item_ids, reconsider_kept=reconsider_kept,
            now_iso=engine_runtime._now_iso(), current_approval=_held_files_current_approval,
        )

    def _keep_motion_held_originals_action(normalized_prefix: str, library_item_ids: list[int]) -> ActionPayload:
        blocker = production_action_blocker(config, normalized_prefix)
        if blocker is not None:
            return blocker
        return keep_motion_held_originals(config, normalized_prefix, library_item_ids, now_iso=engine_runtime._now_iso())

    def _put_original_back_action(normalized_prefix: str, library_item_id: int, check_cancelled: Callable[[], None]) -> ActionPayload:
        blocker = production_action_blocker(config, normalized_prefix)
        if blocker is not None:
            return blocker
        return put_original_back_action(config, normalized_prefix, library_item_id, check_cancelled)

    def _validate_folder_outputs_action(
            normalized_prefix: str,
            scope_membership_token: str = "",
    ) -> ActionPayload:
        return validate_folder_outputs_action(
            config,
            normalized_prefix,
            load_active_encode_job_for_prefix_fn=load_active_encode_job_for_prefix,
            load_folder_staged_items_fn=engine_runtime._load_folder_staged_items,
            validate_manifest_items_fn=validate_manifest_items,
            validate_scope_action=lambda connection, prefix: other_scope_action_blocker(
                connection,
                config,
                prefix,
                membership_token=scope_membership_token,
            ),
        )

    def _current_remake_calibration(prefix: str) -> ActionPayload | None:
        with open_readonly_db(config.paths.db_path) as connection:
            redoing = connection.execute(select(season_redos.c.state).where(season_redos.c.prefix == prefix)).scalar_one_or_none()
        if redoing == "running":
            look = cartoon_redo_approval(config, prefix)
            return look.calibration if look else None
        _, calibration = production_calibration(config, prefix, engine_runtime._load_calibration_state)
        return object_dict(calibration) if calibration and engine_runtime._review_gate(calibration).get("can_confirm_full") else None

    def _remake_current_approval(prefix: str) -> ActionPayload | None:
        return production_approval_contract(_current_remake_calibration(prefix) or {})

    def _decide_size_held_action(
            normalized_prefix: str, library_item_id: int | Collection[int], keep: bool,
    ) -> ActionPayload:
        blocker = production_action_blocker(config, normalized_prefix)
        if blocker is not None:
            return blocker

        def validate_items(prefix: str, item_ids: Collection[int]) -> ActionPayload:
            return validate_folder_outputs_action(
                config,
                prefix,
                load_active_encode_job_for_prefix_fn=load_active_encode_job_for_prefix,
                load_folder_staged_items_fn=engine_runtime._load_folder_staged_items,
                validate_manifest_items_fn=validate_manifest_items,
                only_library_item_ids=item_ids,
            )

        return decide_size_held_file(
            config,
            normalized_prefix,
            library_item_id,
            keep=keep,
            now_iso=engine_runtime._now_iso,
            validate_items=validate_items,
            queue_items=lambda prefix, mode, item_ids, approval: _queue_remade_files(
                prefix, mode, item_ids, approval,
                notes="Made again at the owner’s request under the current approved settings.",
            ),
            current_approval=_remake_current_approval,
        )

    def _queue_remade_files(
            prefix: str, mode: str, item_ids: Collection[int], approval: ActionPayload, *, notes: str,
    ) -> ActionPayload:
        try:
            return _queue_encode_action(
                prefix,
                notes,
                False,
                override_policy_holds=mode == HOLD_MODE_SEASON_OVERRIDE,
                override_older_seasons=mode == HOLD_MODE_OLDER_SEASONS,
                older_seasons_confirmed=mode == HOLD_MODE_OLDER_SEASONS,
                only_library_item_ids=tuple(item_ids),
                expected_approval_contract=approval,
            )
        except HTTPException as exc:
            return {"ok": False, "message": str(exc.detail)}

    def _remake_failed_checks(prefix: str, item_ids: Collection[int]) -> ActionPayload:
        return remake_staged_files(
            config,
            prefix,
            item_ids,
            now_iso=engine_runtime._now_iso,
            queue_items=lambda run_prefix, mode, ids, approval: _queue_remade_files(
                run_prefix, mode, ids, approval,
                notes="Made again because its compressed copy didn't pass its check.",
            ),
            current_approval=_remake_current_approval,
            retry_failed_check=True,
        )

    def _remake_superseded_outputs(prefix: str, item_ids: Collection[int]) -> ActionPayload:
        return remake_staged_files(
            config,
            prefix,
            item_ids,
            now_iso=engine_runtime._now_iso,
            queue_items=lambda run_prefix, mode, ids, approval: _queue_remade_files(
                run_prefix, mode, ids, approval,
                notes="Made again because how its kind of content should look changed after it was made.",
            ),
            current_approval=_remake_current_approval,
            superseded=True,
        )

    def _promote_folder_outputs_action(
            normalized_prefix: str,
            scope_membership_token: str = "",
    ) -> ActionPayload:
        return promote_folder_outputs_action(
            config,
            normalized_prefix,
            load_active_encode_job_for_prefix_fn=load_active_encode_job_for_prefix,
            load_calibration_state_fn=engine_runtime._load_calibration_state,
            load_folder_staged_items_fn=engine_runtime._load_folder_staged_items,
            promote_manifest_items_fn=promote_manifest_items,
            validate_scope_action=lambda connection, prefix: other_scope_action_blocker(
                connection,
                config,
                prefix,
                membership_token=scope_membership_token,
            ),
        )

    def _save_profile_action(
            normalized_prefix: str,
            confirm_high_impact: bool,
            confirm_size_tradeoff: bool,
            reviewed_draft_hash: str,
            scope_membership_token: str = "",
            *,
            require_reviewed_draft: bool = False,
    ) -> ActionPayload:
        blocker = _other_scope_action_blocker(normalized_prefix, scope_membership_token)
        if blocker is not None:
            return blocker
        return save_profile_action(
            config,
            normalized_prefix,
            now_iso=engine_runtime._now_iso,
            load_sample_item=engine_runtime._sample_item,
            load_calibration_state=engine_runtime._load_calibration_state_for_boundary,
            calibration_draft_hash=engine_runtime._calibration_draft_hash,
            save_calibration_state=engine_runtime._save_calibration_state,
            load_advice_state=engine_runtime._load_advice_state,
            record_visual_approval_artifact=record_visual_approval_artifact,
            merge_advice_state=engine_runtime._merge_advice_state,
            upsert_override=engine_runtime._upsert_override,
            clear_pending_proposal=engine_runtime._clear_pending_proposal,
            load_latest_failed_target_size_job_state=engine_runtime._load_latest_failed_target_size_job_state,
            confirm_high_impact=confirm_high_impact,
            confirm_size_tradeoff=confirm_size_tradeoff,
            reviewed_draft_hash=reviewed_draft_hash,
            require_reviewed_draft=require_reviewed_draft,
        )

    def _other_scope_action_blocker(
            normalized_prefix: str,
            membership_token: str,
    ) -> dict[str, Any] | None:
        with open_db(config.paths.db_path) as connection:
            return other_scope_action_blocker(
                connection,
                config,
                normalized_prefix,
                membership_token=membership_token,
            )

    def _recover_children_action(
            parent_job_id: str,
            child_ids: list[str],
            token: str | None,
    ) -> dict[str, Any]:
        current_config = load_config(config_path)
        with open_db(current_config.paths.db_path) as connection:
            def approval(parent: dict[str, Any], _manifest: dict[str, Any]) -> dict[str, Any]:
                return child_recovery_approval(
                    current_config, parent,
                    load_calibration_state=engine_runtime._load_calibration_state,
                    review_gate=engine_runtime._review_gate,
                    load_advice_state=engine_runtime._load_advice_state_for_queue,
                )

            def candidates(
                    current_connection: DBClient,
                    parent: dict[str, Any],
                    items: list[dict[str, Any]],
            ) -> dict[str, Any]:
                return child_recovery_candidate_evidence(current_connection, current_config, parent, items)

            if token is None:
                return preview_child_recovery(
                    connection, current_config, parent_job_id, child_ids=child_ids,
                    approval_contract=approval, candidate_eligibility=candidates,
                )
            return apply_child_recovery(
                connection, current_config, parent_job_id, child_ids=child_ids,
                expected_token=token, approval_contract=approval, candidate_eligibility=candidates,
                sync_parent=lambda current_connection, child: sync_encode_job_parent(
                    current_connection, child, engine_runtime._encode_queue_runtime_deps(),
                ),
                now_iso=engine_runtime._now_iso,
            )

    def _decide_size_exception_action(job_id: str, allow: bool, larger_goal_bytes: int | None) -> dict[str, Any]:
        current_config = load_config(config_path)
        with open_db(current_config.paths.db_path) as connection:
            return decide_size_exception(
                connection,
                job_id,
                allow=allow,
                larger_goal_bytes=larger_goal_bytes,
                now_iso=engine_runtime._now_iso,
                sync_parent=lambda current_connection, child: sync_encode_job_parent(
                    current_connection, child, engine_runtime._encode_queue_runtime_deps(),
                ),
            )

    def _pause_encode_queue_action() -> dict[str, Any]:
        return pause_encode_queue_action(
            connection_factory=lambda: open_db(config.paths.db_path),
            config=config,
            now_iso=engine_runtime._now_iso,
        )

    def _resume_encode_queue_action() -> dict[str, Any]:
        return resume_encode_queue_action(
            connection_factory=lambda: open_db(config.paths.db_path),
            config=config,
            now_iso=engine_runtime._now_iso,
        )

    def _save_series_lifecycle_action(normalized_prefix: str, mode: str) -> dict[str, Any]:
        nonlocal config
        normalized_mode = mode.strip().lower()
        with open_db(config.paths.db_path) as connection:
            media_scope = resolve_media_scope(
                connection,
                normalized_prefix,
                library_types=config.library_type_map,
            )
        if media_scope.domain != "tv" or media_scope.kind != "tv_series":
            raise HTTPException(status_code=400, detail="Lifecycle mode can only be set for one TV series.")
        if normalized_mode not in {"auto", "on", "off"}:
            raise HTTPException(status_code=400, detail="Lifecycle mode must be auto, on, or off.")
        update_runtime_folder_policy_values(
            config.paths.runtime_settings_path,
            normalized_prefix,
            section="planning",
            values={"series_lifecycle_mode": normalized_mode},
        )
        config = load_config(config.paths.config_path)
        app.state.config = config
        with open_db(config.paths.db_path) as connection:
            decisions = encode_candidate_decisions(
                connection,
                config,
                prefixes=[normalized_prefix],
            )
            lifecycle = scope_lifecycle_payload_from_decisions(
                normalized_prefix, decisions, read_motion_holds(connection, decisions),
            )
        return {
            "ok": True,
            "message": f"Series lifecycle mode set to {normalized_mode}.",
            "lifecycle": lifecycle,
        }

    def _audio_preset_payload(normalized_prefix: str, snapshot: MediaforceConfig) -> dict[str, Any] | None:
        approval = effective_production_approval(snapshot, normalized_prefix, engine_runtime._load_calibration_state)
        sample_policy = object_dict(approval.calibration.get("policy")) if approval and approval.current else None
        return show_audio_preset_payload(snapshot, normalized_prefix, sample_policy=sample_policy)

    def _decide_genre_sound(enabled: bool) -> dict[str, Any]:
        nonlocal config

        def decide(settings: dict[str, Any]) -> dict[str, Any]:
            if not isinstance(settings.get(SPEECH_GENRE_SETTING), bool):
                settings[SPEECH_GENRE_SETTING] = enabled
            return settings

        saved = update_runtime_settings(config.paths.runtime_settings_path, decide)
        config = load_config(config.paths.config_path)
        app.state.config = config
        return {"ok": saved[SPEECH_GENRE_SETTING] is enabled}

    def _save_audio_preset_action(normalized_prefix: str, preset_key: str) -> dict[str, Any]:
        nonlocal config
        show_prefix = tv_show_prefix(config, normalized_prefix)
        if show_prefix is None:
            raise HTTPException(status_code=400, detail="A sound choice can only be set for a TV show.")
        preset = AUDIO_PRESETS.get(preset_key.strip())
        if preset is None:
            raise HTTPException(status_code=400, detail="Choose a supported sound choice.")
        set_runtime_folder_audio_preset(
            config.paths.runtime_settings_path,
            show_prefix,
            preset.key,
            config.audio,
        )
        config = load_config(config.paths.config_path)
        app.state.config = config
        return {
            "ok": True,
            "message": (
                f"{show_prefix.split('/', 1)[1]} now uses {preset.label} sound, approved seasons included. "
                "Make a new sample to hear it first."
            ),
            "audio_preset": _audio_preset_payload(normalized_prefix, config),
        }

    register_folder_routes(
        app,
        save_series_lifecycle_action=_save_series_lifecycle_action,
        save_audio_preset_action=_save_audio_preset_action,
        decide_genre_sound=_decide_genre_sound,
        accept_ambiguous_motion_action=_accept_ambiguous_motion_action,
        keep_motion_held_originals_action=_keep_motion_held_originals_action,
        put_original_back_action=_put_original_back_action,
        queue_folder_encode_action=_queue_folder_encode_action,
        keep_redo_copy=lambda prefix, item_id: keep_unavailable_redo(config, prefix, item_id),
        set_title_choice=lambda prefix, keep: set_title_choice(config, prefix, keep),
        stop_season=lambda prefix: stop_redo_season(config, prefix),
        redo_season=lambda prefix: _queue_encode_action(prefix, "", False, season_redo=True),
        validate_folder_outputs_action=_validate_folder_outputs_action,
        promote_folder_outputs_action=_promote_folder_outputs_action,
        decide_size_held_action=_decide_size_held_action,
    )

    def _season_payloads(normalized_prefix: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        snapshot = _fresh_app_config()
        now = datetime.now(UTC)
        folder = _sample_inputs_for_folder(normalized_prefix, snapshot, now)
        if folder is None:
            return None
        return folder, _folder_status_payload(normalized_prefix, snapshot, now)

    def _app_sample_kind(prefix: str) -> str | None:
        return sample_approval_kind(
            config, _kinds_payload(), prefix, engine_runtime._load_calibration_state(config, prefix), kind_of=engine_runtime._season_kinds,
        )

    def _app_sample_payload(normalized_prefix: str) -> dict[str, Any] | None:
        preparing = normalized_prefix in sample_preparations
        payloads = _season_payloads(normalized_prefix)
        if payloads is None:
            return None
        folder, status = payloads
        deps = engine_runtime._job_runtime_deps()
        expirations = (folder["hold_deadline"], *(
            calibration_notice_deadline(object_dict(status.get(key)), deps)
            for key in ("exact_calibration_job", "calibration_job")
        ))
        deadline = min((value for value in expirations if value is not None), default=None)
        facts = with_first_sample_question(
            sample_facts(folder, status, review_dir=_fresh_app_config().paths.review_dir, watch_file=watch_detail_file),
            sample_start_waits.values(),
        )
        facts["valid_until"] = deadline.isoformat() if deadline else None
        if preparing or normalized_prefix in sample_preparations:
            return {**facts, "state": "preparing_sample", "action": None, "failure": None, "approval_kind": None}
        return {**facts, "approval_kind": _app_sample_kind(normalized_prefix) if facts["state"] == "ready_to_compare" else None}

    def _approve_app_kind(kind: str, from_prefix: str, reviewed_draft_hash: str | None = None) -> dict[str, Any]:
        return approve_kind_action(
            config, kind, from_prefix, load_calibration_state=engine_runtime._load_calibration_state, kind_of=engine_runtime._season_kinds,
            approved_at=engine_runtime._now_iso(), reviewed_draft_hash=reviewed_draft_hash,
        )

    def _make_app_sample_action(
            normalized_prefix: str, size: str | None, balance: str | None, keep_full_height: bool | None,
    ) -> dict[str, Any]:
        payloads = _season_payloads(normalized_prefix)
        if payloads is None:
            return {"ok": False, "code": "refused", "message": "Mediaforce could not find a file to sample in this folder."}
        return _prepare_sample(*payloads, size, balance, keep_full_height)

    register_app_window_routes(
        app,
        approve_sample_action=lambda prefix, confirm, draft_hash, scope: approve_sample(
            prefix, confirm, draft_hash,
            save_profile=lambda *args: _save_profile_action(*args, require_reviewed_draft=True),
            queue_encode=_queue_folder_encode_action, scope=scope,
            representative_kind=_app_sample_kind(prefix) if scope != "season" else None, approve_kind=_approve_app_kind,
        ),
        make_sample_action=_make_app_sample_action,
        compress_season_action=lambda prefix: start_compressing(prefix, queue_encode=_queue_folder_encode_action),
        player_source=lambda library_item_id, side: player_source(config, library_item_id, side),
        approve_kind_action=_approve_app_kind,
        stop_kind_action=lambda kind: {"ok": True, "stopped": stop_kind_approval(config, kind)},
        retry_animation=_retry_animation,
        kind_size_action=lambda kind, size: choose_kind_size(config, kind, size),
        kind_sample_action=_make_kind_sample,
        kind_picture_action=lambda kind, keep: {"ok": choose_kind_picture_height(config, kind, keep_full_height=keep)},
    )
    from mediaforce.ops.runtime_install import UPDATE_INTENT_NAME
    from mediaforce.web.runtime.app_activity import work_forecast
    from mediaforce.web.runtime.app_computers import WorkHosts, computer_facts, host_deadlines, running_file, work_windows
    from mediaforce.hosts.host_runtime import running_encode_job_query, running_encode_jobs_for_hosts
    from mediaforce.tuning.kind_approvals import kind_retry_deadline

    work_tables = {"summary_encode_jobs", "staged_artifacts", "library_items"}
    facts_lock = threading.Lock()
    progress_query = running_encode_job_query()
    host_jobs = running_encode_job_query(include_progress=False).limit(None)
    cooldown_jobs = select(encode_jobs.c.last_host_json, encode_jobs.c.host_cooldown_until,
                           encode_jobs.c.last_failure_kind, encode_jobs.c.error, encode_jobs.c.attempt_count).where(
        encode_jobs.c.host_cooldown_until.is_not(None),
    )
    forecast_queue = select(encode_jobs.c.manifest_path).where(encode_jobs.c.status == "queued").distinct()

    def _forecast_inputs(connection: DBClient) -> object:
        manifests = tuple(path for path in connection.execute(forecast_queue).scalars() if path)
        state = config.paths.web_state_dir
        return (
            _host_inputs(),
            directory_inputs(state / "kinds", ".json"),
            directory_inputs(state, ".json", exclude=(".job.json",)),
            tuple((path, file_inputs(Path(path))) for path in sorted(manifests)),
        )

    def _fresh_app_config() -> MediaforceConfig:
        snapshot = load_config(config.paths.config_path)
        return replace(snapshot, paths=replace(snapshot.paths, db_path=config.paths.db_path))

    def _app_computer_rows(
            connection: DBClient, snapshot: MediaforceConfig, now: datetime, *, include_windows: bool = True,
    ) -> list[dict[str, Any]]:
        def collect() -> WorkHosts:
            rows = engine_runtime._host_runtime_rows(connection, snapshot, collect_statuses=engine_runtime._cached_host_statuses, now=now, include_progress=False)
            deadlines = [deadline for row in rows for deadline in host_deadlines(row, now)]
            return WorkHosts(rows, now, min(deadlines, default=datetime.max.replace(tzinfo=UTC)))

        with facts_lock:
            hosts = reuse_library_calculation(
                connection, "app_work_hosts", [host_jobs, cooldown_jobs],
                _host_inputs(include_last_answer=True), collect, reusable=lambda work: work.current_at(now),
            )
            if not include_windows:
                return hosts.rows
            return reuse_library_calculation(
                connection, "app_work_windows", (), (hosts.observed_at, now.astimezone().date()),
                lambda: work_windows(snapshot, hosts.rows, now),
            ).rows

    def _running_files(connection: DBClient, snapshot: MediaforceConfig) -> dict[str, list[dict[str, Any]]]:
        def collect() -> dict[str, list[dict[str, Any]]]:
            jobs = running_encode_jobs_for_hosts(connection, format_eta_seconds=engine_runtime._format_eta_seconds)
            file_name = catalog_media_names(connection, snapshot.library_type_map)
            files: dict[str, list[dict[str, Any]]] = {}
            for job in jobs:
                files.setdefault(job["host_key"], []).append(running_file(job, None, file_name))
            return files

        with facts_lock:
            return reuse_library_calculation(
                connection, "app_running_files", [progress_query, library_items], snapshot.library_type_map, collect,
            )

    def _computer_facts() -> dict[str, Any]:
        snapshot = _fresh_app_config()
        now = datetime.now(UTC)
        with open_readonly_db(config.paths.db_path) as connection, library_calculations.request(connection):
            return computer_facts(connection, snapshot, _app_computer_rows(connection, snapshot, now), observed_at=now)

    def _running_facts() -> dict[str, Any]:
        now = datetime.now(UTC)
        with open_readonly_db(config.paths.db_path) as connection, library_calculations.request(connection):
            files = _running_files(connection, _fresh_app_config())
        finishes = []
        for running in files.values():
            for file in running:
                if finish := file["finishes_at"]:
                    if datetime.fromisoformat(finish) <= now:
                        file["finishes_at"] = None
                    else:
                        finishes.append(finish)
        return {"files": files, "valid_until": min(finishes, default=None)}

    def _forecast_facts() -> dict[str, Any]:
        snapshot = _fresh_app_config()
        now = datetime.now(UTC)
        with (open_readonly_db(config.paths.db_path) as connection, library_calculations.request(connection),
              _app_kind_snapshot(connection, snapshot)):
            following = next_approved_season(connection, snapshot, load_calibration_state=engine_runtime._load_calibration_state, now=now.timestamp())
            forecast = work_forecast(
                connection, snapshot, _app_computer_rows(connection, snapshot, now), observed_at=now,
                next_season=following.season if following else None,
                storage_admits_work=controller_storage_admission_issue(snapshot, None) is None,
                running_files=_running_files(connection, snapshot),
            )
            if retry := kind_retry_deadline(snapshot, now.timestamp()):
                deadline = datetime.fromtimestamp(retry, UTC).isoformat()
                forecast["valid_until"] = min(forecast.get("valid_until") or deadline, deadline)
            return forecast

    def _cleanup_preview(snapshot: MediaforceConfig, transcode_root: str | None = None) -> dict[str, Any]:
        totals = archive_cleanup_summary(snapshot, transcode_root=transcode_root)
        return {key: totals[key] for key in ("file_count", "total_size_bytes", "waiting_reason") if key in totals}

    def _cleanup_facts() -> dict[str, Any]:
        snapshot = config
        totals = _cleanup_preview(snapshot)
        if totals.get("waiting_reason"):
            totals["valid_until"] = (datetime.now(UTC) + timedelta(seconds=30)).isoformat()
        with open_readonly_db(snapshot.paths.db_path) as connection:
            folders = list_completed_folders(
                connection, archive_root=archive_root_for_cleanup(snapshot),
                folder_group=lambda path: _folder_group(path, library_types=snapshot.library_type_map),
            )
        fields = ("prefix", "title", "subtitle", "scope_label", "archived_backup_count", "archived_backup_size_bytes")
        totals["folders"] = [
            {field: getattr(folder, field) for field in fields} for folder in folders if folder.archived_backup_count > 0
        ]
        return totals

    backup_source_fields = select(
        staged_artifacts.c.library_item_id, staged_artifacts.c.promoted_at, staged_artifacts.c.archived_source_path,
        staged_artifacts.c.bytes_saved, staged_artifacts.c.source_size_bytes,
    ).order_by(staged_artifacts.c.library_item_id)

    def _savings_inputs(connection: DBClient) -> object:
        backup_sources = library_calculations.saved_inputs(connection, [backup_source_fields], observe_committed=True)
        return file_inputs(config.paths.config_path), file_inputs(config.paths.runtime_settings_path), backup_sources

    def _cleanup_inputs(connection: DBClient) -> object:
        deletion = backup_deletion.facts()
        state = deletion["state"] if deletion else None
        if state == "running":
            return state
        tables = {"library_items", "item_events", "season_redos", "source_transitions", "source_moves"}
        changes = library_calculations.committed_inputs(connection, exclude=())
        return (
            state, _savings_inputs(connection), archive_root_for_cleanup(config), _summary_storage_inputs(),
            tuple((key, token) for key, token in changes if key in tables),
        )

    app_summary = AppSummaryRead(config.paths.db_path, library_calculations, _summary_inputs, _window_facts)
    app_summary.add_topic(
        "computers", _computer_facts,
        lambda _: (_host_inputs(include_last_answer=True), file_inputs(config.paths.db_path.parent / "runtime" / UPDATE_INTENT_NAME)),
        include=work_tables,
    )
    app_summary.add_topic(
        "running", _running_facts,
        lambda connection: (file_inputs(config.paths.config_path), library_calculations.saved_inputs(connection, [progress_query])),
        include={"library_items"},
    )
    app_summary.add_topic(
        "forecast", _forecast_facts, _forecast_inputs,
        exclude={"library_item_evidence_state"},
    )
    app_summary.add_topics(
        {"library": partial(_window_facts, library=True),
         **{f"library-{kind}": partial(_library_titles, kind) for kind in ("tv", "movies", "other")}},
        lambda _: _library_inputs(), exclude=library_exclusions,
    )
    app_summary.add_topic("kinds", _kinds_payload, _kind_inputs, include=())
    app_summary.add_topic(
        "savings", _savings_facts, _savings_inputs,
        include={"library_items", "item_events", "motion_keep_decisions", "kept_titles", "season_redos"},
    )
    app_summary.add_topic("cleanup", _cleanup_facts, _cleanup_inputs, include=())
    app_summary.add_topic("backup-deletion", lambda: {"deletion": backup_deletion.facts()}, lambda _: backup_deletion.facts(), include=())
    from mediaforce.hosts.work_window import controller_work_schedule
    from mediaforce.library.media_scopes import scope_ancestor_prefixes, scope_descendant_filter
    from mediaforce.library.picture_damage import picture_check_inputs

    def _detail_inputs(connection: DBClient) -> object:
        snapshot = _fresh_app_config()
        now = datetime.now(UTC)
        window = controller_work_schedule(snapshot, now=now)
        return (
            library_calculations.committed_inputs(connection, exclude=library_exclusions),
            _library_file_inputs(snapshot),
            file_inputs(engine_runtime._scan_job_file(snapshot, None)), _summary_storage_inputs(),
            window.is_open, window.next_opens_at, _library_deadline(connection, now, []),
        )

    def _item_detail_inputs(_: DBClient) -> object:
        return picture_check_inputs(), _host_inputs(), kind_retry_deadline(config, wall_time())

    def _retain_detail(kind: str, prefix: str) -> bool:
        if kind not in {"item", "sample"} or not prefix:
            return False
        is_sample = kind == "sample"
        jobs = calibration_jobs_table if is_sample else encode_jobs
        scope = or_(jobs.c.prefix.in_([prefix, *scope_ancestor_prefixes(prefix)]), scope_descendant_filter(jobs.c.prefix, prefix))
        body = jobs.c.progress_json
        progress_fields = [body] if is_sample else [
            case((func.json_valid(body), func.json_extract(body, "$.progress_state"))),
            case((func.json_valid(body), func.json_extract(body, "$.current_item_rel_path"))),
            case((func.json_valid(body), func.round(func.json_extract(body, "$.percent_complete")))),
        ]
        progress = select(jobs.c.job_id, *progress_fields).where(scope, jobs.c.status.in_(
            ("starting", "running") if is_sample else ("running",),
        )).order_by(jobs.c.job_id)

        progress_checked = float("-inf")
        progress_rows: tuple[object, ...] = ()

        def inputs(connection: DBClient) -> object:
            nonlocal progress_checked, progress_rows
            now = monotonic()
            if now - progress_checked >= DETAIL_PROGRESS_INTERVAL:
                progress_rows = tuple(connection.execute(progress))
                progress_checked = now
            return (
                progress_rows,
                file_inputs(engine_runtime._scan_job_file(config, prefix)) if is_sample else None,
                (prefix in sample_preparations, tuple(wait for wait in sample_start_waits.values() if wait.prefix == prefix)) if is_sample else None,
            )

        def payload() -> dict[str, Any] | None:
            if is_sample:
                return _app_sample_payload(prefix)
            snapshot = _fresh_app_config()
            return item_payload(snapshot, prefix, sound=partial(_audio_preset_payload, snapshot=snapshot),
                                load_calibration_state=engine_runtime._load_calibration_state, computers=engine_runtime._cached_computers,
                                watch_file=watch_detail_file, now=datetime.now(UTC))

        app_summary.retain_detail(f"{kind}/{prefix}", payload, _detail_inputs, inputs, *(() if is_sample else (_item_detail_inputs,)))
        return True

    register_app_summary_routes(app, app_summary, retain_detail=_retain_detail)
    app.state.summary_read = app_summary
    register_child_recovery_routes(app, recover_children_action=_recover_children_action)
    register_size_decision_routes(app, decide_size_exception_action=_decide_size_exception_action)
    register_queue_routes(
        app,
        pause_encode_queue_action=_pause_encode_queue_action,
        resume_encode_queue_action=_resume_encode_queue_action,
        stop_running_file_action=lambda job_id, run: stop_running_file_action(
            job_id, run, connection_factory=lambda: open_db(config.paths.db_path),
            live_encode_job_controller=engine_runtime._live_encode_job_controller,
        ),
    )

    return app


def _folder_display_policy(
        *,
        sample_item: dict[str, Any],
        calibration: dict[str, Any] | None,
        pending_proposal: dict[str, Any] | None,
        summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if calibration:
        calibration_policy = object_dict(calibration.get("policy"))
        if calibration_policy:
            return calibration_policy
    proposal = object_dict(pending_proposal)
    preview_policy = object_dict(proposal.get("preview_policy"))
    if preview_policy:
        return preview_policy
    current_policy = object_dict(proposal.get("current_policy"))
    if current_policy:
        return current_policy
    live_policy = object_dict(object_dict(summary).get("resolved_policy"))
    if live_policy:
        return live_policy
    return object_dict(sample_item.get("resolved_policy"))


@dataclass(frozen=True)
class WebStartupSettings:
    config_path: Path
    host: str
    port: int
    reload_enabled: bool


class MediaforceServer(uvicorn.Server):
    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        cast(FastAPI, self.config.app).state.summary_read.stop_streams()
        await super().shutdown(sockets)


def main(argv: list[str] | None = None) -> None:
    _configure_web_logging()
    args = _parse_web_startup_args(argv)
    from mediaforce.ops.runtime_install import bundled_app_path

    env_path = args.credentials
    bundle = bundled_app_path()
    if bundle is not None:
        from mediaforce.ops.login_item import verify_bundled_startup

        verify_bundled_startup(bundle)
        config = load_config(Path(args.config))
        from mediaforce.ops.controller_deploy import require_update_startup_allowed
        from mediaforce.ops.runtime_install import bundle_service, require_own_support

        require_own_support(bundle, config.paths.db_path, Path.home())
        require_update_startup_allowed(config.paths.db_path, bundle)
        port = bundle_service(bundle)[1]
        if args.port is not None and args.port != port:
            raise SystemExit(f"this app's server uses port {port}")
        args.port = port
        env_path = env_path or config.paths.db_path.parent / ".env"
    if args.credentials is not None:
        with args.credentials.open("rb"):
            pass
    _load_project_env_file(env_path)
    settings = _web_startup_settings(args)
    config = load_config(settings.config_path)
    if settings.reload_enabled:
        os.environ["MEDIAFORCE_CONFIG_PATH"] = str(config.paths.config_path)
        os.environ["MEDIAFORCE_WEB_HOST"] = settings.host
        os.environ["MEDIAFORCE_WEB_PORT"] = str(settings.port)
        uvicorn.run(
            "mediaforce.web.app:create_reloadable_app",
            host=settings.host,
            port=settings.port,
            reload=True,
            factory=True,
            access_log=False,
            log_level="info",
            timeout_graceful_shutdown=10,
        )
        return
    app = create_app(config.paths.config_path, runtime_host=settings.host, runtime_port=settings.port)
    server = MediaforceServer(uvicorn.Config(app, host=settings.host, port=settings.port, access_log=False, log_level="info"))
    with suppress(KeyboardInterrupt):
        server.run()
    if not server.started:
        raise SystemExit(STARTUP_FAILURE)


def _parse_web_startup_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="mediaforce-web", description="Run the Mediaforce server the Mac app talks to.")
    from mediaforce.ops.runtime_install import bundled_app_path

    parser.add_argument("--config", required=bundled_app_path() is not None, help="Path to the TOML config file")
    parser.add_argument("--credentials", type=Path, help="Read credentials from this existing file")
    parser.add_argument("--host", help="Bind host for the FastAPI app")
    parser.add_argument("--port", type=int, help="Bind port for the FastAPI app")
    reload_group = parser.add_mutually_exclusive_group()
    reload_group.add_argument("--reload", dest="reload", action="store_true", help="Enable uvicorn reload mode")
    reload_group.add_argument("--no-reload", dest="reload", action="store_false", help="Disable uvicorn reload mode")
    parser.set_defaults(reload=None)
    return parser.parse_args(argv)


def _web_startup_settings(args: argparse.Namespace) -> WebStartupSettings:
    config_value = _startup_arg_value(args.config) or _startup_env_value("MEDIAFORCE_CONFIG_PATH")
    config_path = Path(config_value or str(DEFAULT_CONFIG_PATH)).expanduser()
    host = _startup_arg_value(args.host) or _default_web_host()
    port = args.port if args.port is not None else _default_web_port()
    reload_enabled = bool(args.reload) if args.reload is not None else _default_web_reload_enabled()
    return WebStartupSettings(
        config_path=config_path,
        host=host,
        port=port,
        reload_enabled=reload_enabled,
    )


def _startup_arg_value(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _startup_env_value(name: str) -> str | None:
    value = _preferred_env(name)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _default_web_port() -> int:
    port_value = _startup_env_value("MEDIAFORCE_WEB_PORT")
    if port_value is None:
        return 8777
    return int(port_value)


def _lifespan_owner_payload(
        *,
        host: str | None = None,
        port: int | None = None,
) -> dict[str, object]:
    return {
        "host": host or _default_web_host(),
        "port": port if port is not None else _default_web_port(),
        "started_at": engine_runtime._now_iso(),
    }


def _configure_web_logging() -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("mediaforce").setLevel(logging.INFO)


def create_reloadable_app() -> FastAPI:
    _configure_web_logging()
    configured_path = _preferred_env("MEDIAFORCE_CONFIG_PATH")
    config_value = configured_path.strip() if configured_path is not None else ""
    config_path = Path(config_value or str(DEFAULT_CONFIG_PATH)).expanduser()
    return create_app(config_path)


def _load_project_env_file(env_path: Path | None = None) -> None:
    env_path = env_path or DEFAULT_CONFIG_PATH.parents[1] / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].strip()
        if "=" not in stripped:
            continue
        key, raw_value = stripped.split("=", 1)
        env_key = key.strip()
        if not env_key:
            continue
        os.environ.setdefault(env_key, _parse_project_env_value(raw_value.strip()))


def _parse_project_env_value(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def _default_web_reload_enabled() -> bool:
    explicit_value = _startup_env_value("MEDIAFORCE_WEB_RELOAD")
    if explicit_value is not None:
        return explicit_value.lower() in {"1", "true", "yes", "on"}
    return False


def _default_web_host() -> str:
    explicit_host = _startup_env_value("MEDIAFORCE_WEB_HOST")
    if explicit_host is not None:
        return explicit_host
    return "127.0.0.1"


def _preferred_env(*names: str, default: str | None = None) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value is not None:
            return value
    return default


def _list_library_detail_cards(
        config: MediaforceConfig, connection: DBClient, *, window_summary: bool = False,
        deadlines: list[datetime] | None = None, now: datetime | None = None,
) -> list[FolderCard]:
    tv_roots = {
        root
        for root, library_type in config.library_type_map.items()
        if library_type == "tv"
    }
    if not tv_roots:
        return []
    decisions = project_candidates(connection, config, prefixes=sorted(tv_roots), now=now)
    if deadlines is not None and (hold_deadline := candidate_hold_deadline(decisions)) is not None:
        deadlines.append(hold_deadline)
    return _folder_cards_for_group(
        config,
        connection,
        folder_group=_season_group_by_folder(config.library_type_map),
        minimum_recommended_savings_bytes=None,
        media_roots=tv_roots,
        window_summary=window_summary,
        candidate_decisions=decisions,
    )


def _season_group_by_folder(library_types: Mapping[str, str]) -> Callable[[str], tuple[str, str, str, str] | None]:
    """A file's TV season group, worked out once per folder, since only the folder decides it."""
    groups: dict[str, tuple[str, str, str, str] | None] = {}

    def folder_group(rel_path: str) -> tuple[str, str, str, str] | None:
        folder, _separator, name = rel_path.rpartition("/")
        # A path ending in a slash or "." names its folder itself, so it does not share the folder's answer.
        if name.strip() in {"", "."}:
            return _tv_season_folder_group(rel_path, library_types=library_types)
        if folder not in groups:
            groups[folder] = _tv_season_folder_group(rel_path, library_types=library_types)
        return groups[folder]

    return folder_group


def _folder_cards_for_group(
        config: MediaforceConfig,
        connection: DBClient,
        *,
        folder_group: Any,
        minimum_recommended_savings_bytes: int | None = MIN_RECOMMENDED_SAVINGS_BYTES,
        rel_path_root: str | None = None,
        media_roots: set[str] | None = None,
        candidate_decisions: list[CandidateDecision] | None = None,
        restrict_to_candidate_items: bool = False,
        include_lifecycle: bool = True,
        include_workflow_states: bool = True,
        window_summary: bool = False,
) -> list[FolderCard]:
    needs_attention_badges: dict[str, dict[str, str | None]] | None = None
    calibration_job_badges: dict[str, dict[str, str | None]] | None = None

    def review_badge_for_prefix(prefix: str) -> dict[str, str | None]:
        nonlocal calibration_job_badges, needs_attention_badges
        if needs_attention_badges is None:
            needs_attention_badges = _folder_needs_attention_badges(connection)
        if calibration_job_badges is None:
            calibration_job_badges = _folder_calibration_job_badges(connection, include_source=True)
        badge = _folder_review_badge(
            config,
            prefix,
            needs_attention_badges=needs_attention_badges,
            calibration_job_badges=calibration_job_badges,
        )
        if prefix in needs_attention_badges:
            return badge
        return {"source": "sample_review", **badge}

    cards = list_folder_cards(
        connection,
        config=config,
        minimum_recommended_savings_bytes=minimum_recommended_savings_bytes,
        folder_group=folder_group,
        age_days=_age_days,
        estimate_savings_bytes=_estimate_savings_bytes,
        review_badge_for_prefix=review_badge_for_prefix,
        rel_path_root=rel_path_root,
        media_roots=media_roots,
        candidate_decisions=candidate_decisions,
        restrict_to_candidate_items=restrict_to_candidate_items,
        include_lifecycle=include_lifecycle,
        include_workflow_states=include_workflow_states,
        window_summary=window_summary,
        approved_output_bytes=approved_output_sizes(config, engine_runtime._load_calibration_state),
    )
    if not include_workflow_states and not include_lifecycle:
        return cards
    return _attach_page_states(connection, config, _attach_media_scopes(connection, config, cards))


def _page_state_sources() -> PageStateSources:
    return PageStateSources(load_calibration_state=engine_runtime._load_calibration_state, load_advice_state=engine_runtime._load_advice_state)


def _attach_page_states(
        connection: DBClient,
        config: MediaforceConfig,
        cards: list[FolderCard],
) -> list[FolderCard]:
    """Give each TV card with a workflow state the page state its folder page leads with."""
    tv_cards = [
        card
        for card in cards
        if card.workflow_state is not None and (card.media_scope or {}).get("domain") == "tv"
    ]
    if not tv_cards:
        return cards
    states = card_page_states(
        connection,
        config,
        [(card.prefix, card.workflow_state, card.lifecycle) for card in tv_cards],
        _page_state_sources(),
    )
    for card in tv_cards:
        card.page_state = states.get(card.prefix)
    return cards


def _attach_media_scopes(
        connection: DBClient,
        config: MediaforceConfig,
        cards: list[FolderCard],
) -> list[FolderCard]:
    missing_cards = [card for card in cards if card.media_scope is None]
    if not missing_cards:
        return cards
    scopes = resolve_media_scopes(
        connection,
        [card.prefix for card in missing_cards],
        library_types=config.library_type_map,
    )
    for card, scope in zip(missing_cards, scopes, strict=True):
        card.media_scope = scope.to_payload()
    return cards


def _folder_badge_prefix(raw_prefix: Any) -> str:
    return raw_prefix.strip().strip("/") if isinstance(raw_prefix, str) else ""


def _folder_needs_attention_badges(connection: DBClient) -> dict[str, dict[str, str | None]]:
    rows = connection.execute(
        select(
            encode_jobs.c.job_id,
            encode_jobs.c.prefix,
            encode_jobs.c.status,
            encode_jobs.c.error,
            encode_jobs.c.waiting_reason,
            encode_jobs.c.progress_json,
        )
        .where(encode_jobs.c.job_kind.in_(DISPLAY_ENCODE_JOB_KINDS))
        .order_by(encode_jobs.c.prefix.asc(), encode_jobs.c.created_at.desc(), literal_column("rowid").desc())
    ).mappings().fetchall()
    badges: dict[str, dict[str, str | None]] = {}
    seen_prefixes: set[str] = set()
    attention_jobs: list[dict[str, Any]] = []
    for row in rows:
        prefix = _folder_badge_prefix(row["prefix"])
        if not prefix or prefix in seen_prefixes:
            continue
        seen_prefixes.add(prefix)
        groups = unfinished_breakdown_groups(row["progress_json"])
        # A folder still working keeps its badge when some of its files already need the owner.
        if str(row["status"] or "") != "needs_attention" and not any(group.get("needs_owner") for group in groups):
            continue
        attention_jobs.append({"job_id": str(row["job_id"]), "prefix": prefix})
        badges[prefix] = {
            "label": "Needs attention",
            "tone": "warning",
            "detail": (
                unfinished_breakdown_summary(groups)
                or plain_failure_summary(row["error"], waiting_reason=row["waiting_reason"])
            ),
        }
    counts = encode_job_attention_counts(connection, attention_jobs) if attention_jobs else {}
    for job in attention_jobs:
        current = counts.get(str(job["job_id"]))
        if current is None:
            continue
        prefix = str(job["prefix"])
        if sum(current.values()) == 0:
            del badges[prefix]
        else:
            badges[prefix]["detail"] = unfinished_items_summary(current)
    return badges


def _folder_calibration_job_badges(connection: DBClient, *, include_source: bool = False) -> dict[str, dict[str, str | None]]:
    rows = connection.execute(
        select(
            calibration_jobs_table.c.prefix,
            calibration_jobs_table.c.status,
            calibration_jobs_table.c.lane,
            calibration_jobs_table.c.error,
        )
        .order_by(
            calibration_jobs_table.c.prefix.asc(),
            calibration_jobs_table.c.created_at.desc(),
            literal_column("rowid").desc(),
        )
    ).mappings().fetchall()
    badges: dict[str, dict[str, str | None]] = {}
    seen_prefixes: set[str] = set()
    for row in rows:
        prefix = _folder_badge_prefix(row["prefix"])
        if not prefix or prefix in seen_prefixes:
            continue
        seen_prefixes.add(prefix)
        badge = _calibration_job_badge(
            status=str(row["status"] or ""),
            lane=str(row["lane"] or "sample"),
            error=row["error"],
        )
        if badge is not None:
            if include_source and row["status"] in {"queued", "running"}:
                badge["source"] = "automatic_sample"
            badges[prefix] = badge
    return badges


def _calibration_job_badge(*, status: str, lane: str, error: Any) -> dict[str, str | None] | None:
    mode = "full" if lane == "full" else "sample"
    if status == "running":
        return {
            "label": "Proof running" if mode == "full" else "Sample running",
            "tone": "attention",
            "detail": "Compressing a whole file to check the result." if mode == "full" else "Making a sample now.",
        }
    if status == "queued":
        return {
            "label": "Proof queued" if mode == "full" else "Sample queued",
            "tone": "attention",
            "detail": "Waiting for a free computer.",
        }
    if status == "pending_review":
        return {"label": "Review pending", "tone": "attention", "detail": None}
    if status == "failed":
        return {
            "label": "Proof failed" if mode == "full" else "Sample failed",
            "tone": "warning",
            "detail": plain_failure_summary(error),
        }
    if status == "stopped":
        return {
            "label": "Proof stopped" if mode == "full" else "Sample stopped",
            "tone": "warning",
            "detail": plain_failure_summary(error),
        }
    return None


def _folder_review_badge(
        config: MediaforceConfig,
        prefix: str,
        connection: DBClient | None = None,
        needs_attention_badges: dict[str, dict[str, str | None]] | None = None,
        calibration_job_badges: dict[str, dict[str, str | None]] | None = None,
) -> dict[str, str | None]:
    if needs_attention_badges is None and connection is not None:
        needs_attention_badges = _folder_needs_attention_badges(connection)
    if needs_attention_badges is not None and (badge := needs_attention_badges.get(prefix)) is not None:
        return badge

    if calibration_job_badges is not None:
        badge = calibration_job_badges.get(prefix)
        if badge is not None:
            return badge
    elif connection is not None:
        calibration_job = engine_runtime._load_job_state(connection, config, prefix)
        if calibration_job is not None:
            badge = _calibration_job_badge(
                status=str(calibration_job.get("status") or ""),
                lane=str(calibration_job.get("lane") or calibration_job.get("mode") or "sample"),
                error=calibration_job.get("error"),
            )
            if badge is not None:
                return badge

    if engine_runtime._load_pending_proposal(config, prefix) is not None:
        return {
            "label": "Sample plan ready",
            "tone": "attention",
            "detail": "A sample plan is waiting for review.",
        }

    calibration = engine_runtime._load_calibration_state(config, prefix)
    if calibration is None:
        return {"label": None, "tone": None}

    review_gate = engine_runtime._review_gate(calibration)
    if review_gate.get("status") == "accepted":
        return {"label": "Approved draft", "tone": "ok"}

    if bool(calibration.get("browser_review_ready")):
        return {"label": "Ready to review", "tone": "attention"}

    if bool(calibration.get("review_media_ready")):
        return {"label": "Refresh review", "tone": "warning"}

    if str(calibration.get("mode") or "sample") == "sample":
        return {"label": "Sample needs rerun", "tone": "warning"}

    return {"label": None, "tone": None}


# Reads each folder as saved; the approval resolver also finds kind approvals through it.
def _folder_group(
        rel_path: str,
        *,
        library_types: Mapping[str, str] | None = None,
) -> tuple[str, str, str, str] | None:
    scope = media_group_scope_for_rel_path(rel_path, library_types=library_types)
    return scope.group_tuple() if scope is not None else None


def _movie_folder_group(
        rel_path: str,
        *,
        library_types: Mapping[str, str] | None = None,
) -> tuple[str, str, str, str] | None:
    scope = media_group_scope_for_rel_path(rel_path, library_types=library_types)
    if scope is None or scope.domain != "movie":
        return None
    return scope.group_tuple()


def _tv_season_folder_group(
        rel_path: str,
        *,
        library_types: Mapping[str, str] | None = None,
) -> tuple[str, str, str, str] | None:
    scope = media_group_scope_for_rel_path(rel_path, library_types=library_types)
    if scope is None or scope.kind != "tv_season":
        return None
    return scope.group_tuple()


def _estimate_savings_bytes(*, size_bytes: int, video_codec: str, audio_summary_json: str) -> int:
    video_ratio = {
        "h264": 0.42,
        "mpeg4": 0.4,
        "vc1": 0.36,
        "hevc": 0.16,
        "h265": 0.16,
        "av1": 0.03,
    }.get(video_codec.lower(), 0.2)
    audio_ratio = 0.0
    try:
        audio_tracks = json.loads(audio_summary_json)
    except json.JSONDecodeError:
        audio_tracks = []
    for track in audio_tracks:
        codec_name = str(track.get("codec_name") or "").lower()
        channels = int(track.get("channels") or 0)
        if codec_name in {"dts", "dtshd", "truehd", "flac", "pcm_s16le", "pcm_s24le"}:
            audio_ratio += 0.05 if channels >= 6 else 0.025
        elif codec_name in {"ac3", "eac3"}:
            audio_ratio += 0.025 if channels >= 6 else 0.012
    total_ratio = min(video_ratio + audio_ratio, 0.7)
    return int(size_bytes * total_ratio)


@lru_cache(maxsize=4096)
def _age_days(source_path: str) -> float:
    try:
        stat_result = Path(source_path).stat()
    except OSError:
        return 0.0
    created_at = getattr(stat_result, "st_birthtime", None)
    if created_at is None:
        created_at = stat_result.st_mtime
    age_seconds = max(datetime.now(tz=UTC).timestamp() - float(created_at), 0.0)
    return age_seconds / 86400.0


def _age_multiplier(age_days: float) -> float:
    if age_days >= 730:
        return 1.25
    if age_days >= 365:
        return 1.16
    if age_days >= 180:
        return 1.08
    if age_days <= 30:
        return 0.88
    if age_days <= 90:
        return 0.95
    return 1.0


def _request_triggers_periodic_cleanup(method: str, path: str = "") -> bool:
    return method.upper() not in {"GET", "HEAD", "OPTIONS"} and path.rstrip("/") not in {
        CHILD_RECOVERY_PREVIEW_PATH,
        CHILD_RECOVERY_APPLY_PATH,
    }
