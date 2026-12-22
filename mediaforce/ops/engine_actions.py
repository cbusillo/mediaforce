import logging
import threading
from collections.abc import Callable, Collection, Mapping
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from time import time as wall_time
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select

from mediaforce.advising.folder_ai_tuning import (
    FolderAiTuneDeps,
    folder_ai_tune_action,
    folder_ai_tune_confirm_action,
)
from mediaforce.advising.routing import AdvisorRouting
from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient, open_db, open_readonly_db
from mediaforce.core.db_tables import season_redos
from mediaforce.core.media_storage import probe_detail_file
from mediaforce.core.type_defs import float_value, int_value, object_dict
from mediaforce.encoding.automatic_publish import publish_checked_files_once
from mediaforce.encoding.encode_queue import (
    clear_terminal_encode_jobs_for_prefix,
    load_active_encode_job_for_prefix,
    save_encode_job,
)
from mediaforce.encoding.encode_runtime import (
    prepare_terminal_encode_job_for_requeue as runtime_prepare_terminal_encode_job_for_requeue,
)
from mediaforce.encoding.folder_actions import (
    ActionPayload,
    production_action_blocker,
    queue_folder_encode_action,
)
from mediaforce.encoding.production_holds import (
    HOLD_REFUSED,
    ClearedHoldGroup,
    join_cleared_held_files,
)
from mediaforce.encoding.production_holds import (
    MODE_OLDER_SEASONS as HOLD_MODE_OLDER_SEASONS,
)
from mediaforce.encoding.production_holds import (
    MODE_SEASON_OVERRIDE as HOLD_MODE_SEASON_OVERRIDE,
)
from mediaforce.encoding.redo_actions import cartoon_redo_approval
from mediaforce.encoding.size_held import remake_staged_files
from mediaforce.encoding.size_search_retry import retry_changed_size_searches
from mediaforce.execution import (
    resolve_stream_budget_ledger,
)
from mediaforce.library.calculation_reuse import LibraryCalculations
from mediaforce.library.candidate_selection import (
    CandidateDecision,
    MotionHolds,
    candidate_hold_deadline,
    encode_candidate_decisions,
    project_candidates,
    scope_lifecycle_payload_from_decisions,
)
from mediaforce.library.folder_profiles import inspect_prefix
from mediaforce.library.folder_status import folder_status_payload
from mediaforce.library.media_scopes import (
    catalog_media_names,
    resolve_media_scope,
    resolve_media_scopes,
)
from mediaforce.library.motion_holds import read_motion_holds
from mediaforce.library.movie_library import load_movie_library_payload
from mediaforce.library.other_library import (
    load_other_library_payload,
    other_group_scope_for_rel_path,
    other_scope_action_blocker,
)
from mediaforce.library.other_profiles import OTHER_FOLDER_SCOPE_MAX_ITEMS
from mediaforce.library.page_state import (
    catalog_title_cards,
    folder_page_state,
    library_file_sample_cards,
)
from mediaforce.library.representatives import (
    load_representative_selection,
    public_representative_item,
)
from mediaforce.ops import engine_runtime
from mediaforce.ops.operator_work import BoundedEvidenceRunner
from mediaforce.tuning.calibration_jobs import load_job, sample_failures_in_a_row
from mediaforce.tuning.compression_intent import compression_intent_options
from mediaforce.tuning.folder_tuning_advice import (
    matching_request_history as runtime_matching_request_history,
)
from mediaforce.tuning.folder_tuning_advice import (
    operator_requested_experiment as runtime_operator_requested_experiment,
)
from mediaforce.tuning.folder_tuning_helpers import (
    load_json_object,
    proposal_alignment_issue,
    proposal_signal_copy,
    recent_tuning_sessions,
    size_budget_sample_analysis,
)
from mediaforce.tuning.kind_approvals import (
    CARTOON,
    background_queue_blocker,
    kind_snapshot,
    next_kind_season,
    record_kind_attempt,
    selected_cartoon_size,
)
from mediaforce.tuning.production_approval import (
    effective_production_approval,
    production_approval_contract,
    production_approval_identity,
    production_calibration,
)
from mediaforce.tuning.samples import (
    SAMPLE_REMAKE_LIMIT,
    SamplePreparations,
    SampleStartWait,
    make_sample,
    prepare_waiting_samples,
)
from mediaforce.tuning.size_goals import (
    guided_size_goal_options,
    operator_intent_from_policy,
    tallest_picture,
)
from mediaforce.tuning.target_provenance import (
    exact_item_target_provenance_blocker,
    target_size_provenance,
)
from mediaforce.tuning.tuning_memory import (
    record_tuning_session,
)

LOGGER = logging.getLogger("mediaforce.web.app")


class EngineActions:
    def __init__(
            self, current_config: Callable[[], MediaforceConfig], load_config: Callable[[Path], MediaforceConfig], *,
            library_calculations: LibraryCalculations, read_kind_facts: Callable[[], dict[str, Any]],
            advisor_routing: AdvisorRouting,
    ) -> None:
        self._current_config = current_config
        self._load_config = load_config
        self._library_calculations = library_calculations
        self._read_kind_facts = read_kind_facts
        self._advisor_routing = advisor_routing
        self._movie_calculations = LibraryCalculations()
        self._other_calculations = LibraryCalculations()
        self.sample_preparations = SamplePreparations()
        self.sample_start_waits: dict[str, SampleStartWait] = {}

    @property
    def config(self) -> MediaforceConfig:
        return self._current_config()

    def movie_library(
            self,
            connection: DBClient, *, summary: bool = False, decisions: list[CandidateDecision] | None = None, motion: MotionHolds | None = None,
            window_config: MediaforceConfig | None = None,
    ) -> dict[str, Any]:
        library_config = window_config or self.config
        with self._movie_calculations.request(connection):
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
            cards = engine_runtime._folder_cards_for_group(
                library_config,
                connection,
                folder_group=lambda rel_path: engine_runtime._movie_folder_group(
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
            library["titles"] = catalog_title_cards(connection, library_config, engine_runtime._page_state_sources(), library["titles"])
            return library


    def other_library(
            self,
            connection: DBClient, *, summary: bool = False, decisions: list[CandidateDecision] | None = None, motion: MotionHolds | None = None,
            window_config: MediaforceConfig | None = None,
    ) -> dict[str, Any]:
        library_config = window_config or self.config
        with self._other_calculations.request(connection):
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
            cards = engine_runtime._folder_cards_for_group(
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
            library["work_units"] = catalog_title_cards(connection, library_config, engine_runtime._page_state_sources(), library["work_units"])
            return library


    def _folder_status_payload(self, normalized_prefix: str, snapshot: MediaforceConfig, now: datetime) -> dict[str, Any]:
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
                engine_runtime._page_state_sources(),
                staged_integrity=staged_integrity,
                lifecycle=lifecycle,
            ),
        )


    def _sample_inputs_for_folder(self, normalized_prefix: str, snapshot: MediaforceConfig, now: datetime) -> dict[str, Any] | None:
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
        policy = engine_runtime._folder_display_policy(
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


    def _recent_tuning_sessions(self, connection: DBClient, prefix: str, limit: int = 8) -> list[dict[str, Any]]:
        return recent_tuning_sessions(connection, prefix, load_json_object_fn=self._load_json_object, limit=limit)


    def _proposal_signal_copy(
            self,
            note: str,
            operator_request: dict[str, Any] | None,
            has_calibration: bool,
            request_disposition: str | None = None,
    ) -> str:
        return proposal_signal_copy(note, operator_request, has_calibration, request_disposition)


    def _load_json_object(self, raw: str) -> dict[str, Any]:
        return load_json_object(raw)


    def _proposal_alignment_issue(
            self,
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
            self,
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
            advisor_routing=self._advisor_routing,
        )


    def _folder_ai_tune_deps(self) -> FolderAiTuneDeps:
        return FolderAiTuneDeps(
            resolve_sample_host=engine_runtime._resolve_sample_host,
            load_job_state=engine_runtime._load_job_state,
            load_retryable_sample_job_state=engine_runtime._load_retryable_sample_job_state,
            load_latest_failed_sample_job_state=engine_runtime._load_latest_failed_sample_job_state,
            sample_item=engine_runtime._sample_item,
            operator_requested_experiment=self._operator_requested_experiment_for_config,
            load_calibration_state=engine_runtime._load_calibration_state,
            load_boundary_calibration_state=engine_runtime._load_calibration_state_for_boundary,
            recent_tuning_sessions=self._recent_tuning_sessions,
            matching_request_history=runtime_matching_request_history,
            metric_support=engine_runtime._metric_support,
            maybe_seed_baseline_policy=engine_runtime._maybe_seed_baseline_policy,
            seed_advice_payload=engine_runtime._seed_advice_payload,
            proposal_alignment_issue=self._proposal_alignment_issue,
            now_iso=engine_runtime._now_iso,
            proposal_signal_copy=self._proposal_signal_copy,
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
            advisor_routing=self._advisor_routing,
            save_job_state=engine_runtime._save_job_state,
            clear_pending_proposal=engine_runtime._clear_pending_proposal,
            record_tuning_session=record_tuning_session,
        )


    def _folder_ai_tune_action(
            self,
            normalized_prefix: str,
            note: str,
            host_key: str,
            operator_intent: dict[str, Any] | None = None,
            scope_membership_token: str = "",
    ) -> dict[str, Any]:
        blocker = production_action_blocker(self.config, normalized_prefix)
        if blocker is not None:
            return blocker
        blocker = self.other_scope_blocker(normalized_prefix, scope_membership_token)
        if blocker is not None:
            return blocker
        return folder_ai_tune_action(
            self.config,
            self._folder_ai_tune_deps(),
            normalized_prefix,
            note,
            host_key,
            operator_intent,
        )


    def _folder_ai_tune_confirm_action(
            self,
            normalized_prefix: str,
            proposal_id: str,
            scope_membership_token: str = "",
    ) -> dict[str, Any]:
        blocker = production_action_blocker(self.config, normalized_prefix)
        if blocker is not None:
            return blocker
        blocker = self.other_scope_blocker(normalized_prefix, scope_membership_token)
        if blocker is not None:
            return blocker
        return folder_ai_tune_confirm_action(
            self.config,
            self._folder_ai_tune_deps(),
            normalized_prefix,
            proposal_id,
        )


    def queue_encode(
            self,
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
        current_config = self._load_config(self.config.paths.config_path)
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


    def _held_files_current_approval(self, prefix: str) -> str | None:
        calibration = self._current_remake_calibration(prefix)
        return production_approval_identity(calibration) if calibration is not None else None


    def _queue_held_files(self, group: ClearedHoldGroup) -> ActionPayload:
        try:
            return self.queue_encode(
                group.prefix,
                "Joined production after its motion-pattern check cleared.",
                False,
                override_policy_holds=group.mode == HOLD_MODE_SEASON_OVERRIDE,
                override_older_seasons=group.mode == HOLD_MODE_OLDER_SEASONS,
                older_seasons_confirmed=group.mode == HOLD_MODE_OLDER_SEASONS,
                only_library_item_ids=group.library_item_ids,
                expected_approval_contract=self.remake_current_approval(group.prefix),
            )
        except HTTPException as exc:
            return {"ok": False, "code": HOLD_REFUSED, "message": str(exc.detail)}


    def _join_cleared_held_files(self) -> None:
        for result in join_cleared_held_files(
                lambda: open_db(self.config.paths.db_path),
                current_approval=self._held_files_current_approval,
                queue_held_files=self._queue_held_files,
                now_iso=engine_runtime._now_iso,
        ):
            if result.get("ok"):
                LOGGER.info("Held files joining production: %s", result.get("message") or result.get("code"))

        retry_changed_size_searches(self._load_config(self.config.paths.config_path), self._queue_changed_size_search, engine_runtime._load_calibration_state, engine_runtime._cached_computers)


    def _queue_changed_size_search(self, path: str, job_id: str) -> None:
        try:
            self.queue_encode(path, "Measuring again after a change.", False, size_search_job=job_id)
        except HTTPException as exc:
            LOGGER.debug("Size search for %s waits: %s", path, exc.detail)


    def _queue_next_kind_season(self) -> None:
        # The season is chosen and its connection closed before queueing opens its own write transaction.
        with open_db(self.config.paths.db_path) as connection:
            chosen = next_kind_season(connection, self.config, load_calibration_state=engine_runtime._load_calibration_state, now=wall_time(),
                                      computers=engine_runtime._cached_computers(connection, self.config))
        if chosen is None:
            return
        season = chosen.season
        selected_files = chosen.files
        try:
            result = self.queue_encode(
                season, "Queued under its current approval.", False,
                only_library_item_ids=selected_files,
                admission_blocker=lambda queue_connection, queue_config: background_queue_blocker(
                    queue_connection, queue_config, season, library_item_ids=selected_files,
                    computers=engine_runtime._cached_computers(queue_connection, queue_config),
                ),
            )
        except HTTPException as refusal:
            result = {"ok": False, "message": str(refusal.detail)}
        record_kind_attempt(self.config, chosen, result, at=wall_time())
        if result.get("ok"):
            LOGGER.info("Queued approved season %s", season)


    def prepare_sample(
            self,
            folder: Mapping[str, Any], status: Mapping[str, Any], size: str | None = None,
            balance: str | None = None, keep_full_height: bool | None = None, *, group_size_mb: float | None = None,
    ) -> dict[str, Any]:
        result = self.sample_preparations.run(str(folder["prefix"]), lambda: make_sample(
            folder, status, size, balance, ai_tune=self._folder_ai_tune_action, retry_saved=self._folder_ai_tune_confirm_action,
            keep_full_height=keep_full_height, group_size_mb=group_size_mb,
        ))
        if result.get("ok"):
            LOGGER.info("Making the sample for %s", folder["prefix"])
        return result


    def _prepare_group_sample(self, kind: str, folder: Mapping[str, Any], status: Mapping[str, Any]) -> dict[str, Any]:
        if kind == CARTOON and effective_production_approval(self.config, str(folder["prefix"]), engine_runtime._load_calibration_state) is not None:
            return {"ok": False, "code": "approval_scope_changed"}
        return self.prepare_sample(folder, status, group_size_mb=selected_cartoon_size(self.config) if kind == CARTOON else None)


    def make_kind_sample(self, kind: str, prefix: str) -> dict[str, Any]:
        offered = {show["sample_season"] for entry in self._read_kind_facts()["kinds"] if entry["kind"] == kind and not entry["approval"]
                   for show in entry["shows"]}
        if not prefix or prefix not in offered:
            return {"ok": False, "code": "approval_scope_changed"}
        payloads = self.season_payloads(prefix)
        if payloads is None:
            return {"ok": False, "code": "refused"}
        return self._prepare_group_sample(kind, *payloads)


    def _remake_waiting_samples(self) -> None:
        with open_db(self.config.paths.db_path) as connection, self._library_calculations.request(connection), kind_snapshot(connection, self.config, engine_runtime._load_calibration_state):
            cards = [{"prefix": card.prefix, "page_state": card.page_state}
                     for card in engine_runtime._list_library_detail_cards(self.config, connection, window_summary=True)]
            catalog = self.movie_library(connection, summary=True)["titles"] + self.other_library(connection, summary=True)["work_units"]
            cards.extend(catalog)
            cards.extend(library_file_sample_cards(connection, self.config, engine_runtime._page_state_sources(), {card["prefix"] for card in catalog}))

        self.sample_start_waits = prepare_waiting_samples(cards, self._read_kind_facts()["kinds"], load_payloads=self.season_payloads,
                                                     failed_in_a_row=self._sample_failures_in_a_row, make=self.prepare_sample, make_group=self._prepare_group_sample, previous=self.sample_start_waits)


    def _sample_failures_in_a_row(self, season: str) -> int:
        with open_db(self.config.paths.db_path) as connection:
            return sample_failures_in_a_row(connection, season, limit=SAMPLE_REMAKE_LIMIT)


    def _current_remake_calibration(self, prefix: str) -> ActionPayload | None:
        with open_readonly_db(self.config.paths.db_path) as connection:
            redoing = connection.execute(select(season_redos.c.state).where(season_redos.c.prefix == prefix)).scalar_one_or_none()
        if redoing == "running":
            look = cartoon_redo_approval(self.config, prefix)
            return look.calibration if look else None
        _, calibration = production_calibration(self.config, prefix, engine_runtime._load_calibration_state)
        return object_dict(calibration) if calibration and engine_runtime._review_gate(calibration).get("can_confirm_full") else None


    def remake_current_approval(self, prefix: str) -> ActionPayload | None:
        return production_approval_contract(self._current_remake_calibration(prefix) or {})


    def queue_remade_files(
            self,
            prefix: str, mode: str, item_ids: Collection[int], approval: ActionPayload, *, notes: str,
    ) -> ActionPayload:
        try:
            return self.queue_encode(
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


    def _remake_failed_checks(self, prefix: str, item_ids: Collection[int]) -> ActionPayload:
        return remake_staged_files(
            self.config,
            prefix,
            item_ids,
            now_iso=engine_runtime._now_iso,
            queue_items=lambda run_prefix, mode, ids, approval: self.queue_remade_files(
                run_prefix, mode, ids, approval,
                notes="Made again because its compressed copy didn't pass its check.",
            ),
            current_approval=self.remake_current_approval,
            retry_failed_check=True,
        )


    def _remake_superseded_outputs(self, prefix: str, item_ids: Collection[int]) -> ActionPayload:
        return remake_staged_files(
            self.config,
            prefix,
            item_ids,
            now_iso=engine_runtime._now_iso,
            queue_items=lambda run_prefix, mode, ids, approval: self.queue_remade_files(
                run_prefix, mode, ids, approval,
                notes="Made again because how its kind of content should look changed after it was made.",
            ),
            current_approval=self.remake_current_approval,
            superseded=True,
        )


    def other_scope_blocker(
            self,
            normalized_prefix: str,
            membership_token: str,
    ) -> dict[str, Any] | None:
        with open_db(self.config.paths.db_path) as connection:
            return other_scope_action_blocker(
                connection,
                self.config,
                normalized_prefix,
                membership_token=membership_token,
            )


    def season_payloads(self, normalized_prefix: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        snapshot = self.fresh_config()
        now = datetime.now(UTC)
        folder = self._sample_inputs_for_folder(normalized_prefix, snapshot, now)
        if folder is None:
            return None
        return folder, self._folder_status_payload(normalized_prefix, snapshot, now)


    def fresh_config(self) -> MediaforceConfig:
        snapshot = self._load_config(self.config.paths.config_path)
        return replace(snapshot, paths=replace(snapshot.paths, db_path=self.config.paths.db_path))

    def start_workers(self, evidence_runner: BoundedEvidenceRunner) -> engine_runtime.BackgroundWorkerRuntime | None:
        return engine_runtime._start_background_workers(
            self.config,
            evidence_runner=evidence_runner,
            held_files_sweep=self._join_cleared_held_files,
            kind_seasons_sweep=self._queue_next_kind_season,
            sample_remake_sweep=self._remake_waiting_samples,
            automatic_publish_sweep=self._publish_checked_files,
        )

    def _publish_checked_files(self, stop_event: threading.Event) -> None:
        publish_checked_files_once(
            self._load_config(self.config.paths.config_path), load_calibration_state=engine_runtime._load_calibration_state,
            remake_files=self._remake_failed_checks, stop_event=stop_event,
            remake_superseded=self._remake_superseded_outputs,
        )
