"""One approval covers every season of a kind of content, and a folder's own decision still comes first (#1047)."""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from collections.abc import Collection
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException
from test_web_route_security import _get_response, _json_request, _route_endpoint
from test_page_state import _review_ready
from sqlalchemy import create_engine, select
from test_content_kinds import _admit_historical_original, _fingerprint, _item as _content_item, _save_probe

from mediaforce.core.config import ConfigPaths, MediaforceConfig, upsert_runtime_folder_policy_override
from mediaforce.core.db import DBClient, open_db, reset_engine_cache
from mediaforce.core.db_tables import animation_sorts, calibration_jobs, encode_jobs, library_item_evidence_state, library_items, metadata, motion_keep_decisions, series_metadata, source_measurements, \
    source_transitions, staged_artifacts
from mediaforce.encoding.encode_queue import DEFAULT_QUEUE_NAME, clear_terminal_encode_jobs_for_prefix, encode_run_manifest_files, \
    encode_run_manifest_rel_paths, load_encode_job, save_encode_job, save_queue_state
from mediaforce.encoding.free_space import ReservePreflight
from mediaforce.web.runtime.decision_evidence import CadenceQueuePartition
from mediaforce.web.runtime.encode_runtime import CONTROLLER_RESTART_STOP_REASON, KEPT_ORIGINAL_TERMINAL_REASON, unfinished_child_reason
from mediaforce.library.animation_probe import ANIMATION_PROBE
from mediaforce.library.calculation_reuse import LibraryCalculations
from mediaforce.library.content_kinds import look_group
from mediaforce.library.source_evidence import append_measurement, append_version
from mediaforce.library.workflow_state import build_folder_workflow_state
from mediaforce.encoding.staging import FAR_BELOW_PREDICTION_CHECK
from mediaforce.web.runtime.episode_progress import load_season_episode_progress
from mediaforce.web.runtime.app_samples import approve_sample, kind_sample_candidates, sample_moments
from mediaforce.web.runtime.folder_actions import queue_folder_encode_action
from mediaforce.web.runtime.folder_state import save_calibration_state
from mediaforce.web.runtime.app_window import app_window_payload, library_file_sample_cards
from mediaforce.web.routes.app_window import register_app_window_routes
from mediaforce.web.runtime.folder_tuning_advice import calibration_policy_hash, review_gate
from mediaforce.web.runtime.kind_approvals import APPROVABLE_KINDS, APPROVAL_NOT_CURRENT_CODE, KIND_IS_ONE_TIME_CODE, \
    KIND_QUEUE_WAITS_CODE, KIND_RETRY_SECONDS, SIZE_GOAL_NOT_SCALABLE_CODE, KindAwareLoader, KindSeason, SeasonKinds, \
    NO_FOLDER_APPROVAL_CODE, SOURCE_KIND_DIFFERS_CODE, approve_kind, approve_kind_action, background_queue_blocker, choose_kind_picture_height, choose_kind_size, kind_snapshot, kinds_payload, load_kind_approval, \
    migrate_kind_approvals, movie_queue_facts, next_kind_season, record_kind_attempt, sample_approval_kind, stop_kind_approval
from mediaforce.web.runtime.page_state import PageStateFacts, PageStateSources, card_page_states, decide_page_state
from mediaforce.web.runtime.folder_cards import list_folder_cards
from mediaforce.web.runtime.production_approval import approved_output_sizes, effective_production_approval, \
    production_approval_contract, production_approval_matches, production_calibration, with_kind_picture_height

APPROVED_SEASON = "tv/Drama/Season 1"
SEASON = "tv/Thriller/Season 2"
EPISODE = f"{SEASON}/Thriller.S02E01.mkv"
OTHER_SEASON = "tv/Sitcom/Season 1"
LIVE_ACTION = "live_action"


def _config(tmp_path: Path) -> MediaforceConfig:
    return MediaforceConfig(
        raw={"video": {}, "audio": {}, "subtitle": {}, "planning": {"series_lifecycle_mode": "auto"},
             "media": {"libraries": [{"key": "tv", "path": str(tmp_path / "tv"), "type": "tv", "availability": "production"}]}},
        paths=ConfigPaths(project_root=tmp_path, config_path=tmp_path / "config.toml", db_path=tmp_path / "library.sqlite3",
                          run_manifest_dir=tmp_path / "runs", web_state_dir=tmp_path / "web", review_dir=tmp_path / "review",
                          runtime_settings_path=tmp_path / "runtime.json", runtime_reservation_dir=tmp_path / "reservations"),
    )


def _finished_sample(config: MediaforceConfig, prefix: str, at: str = "2026-10-28T00:00:00+00:00") -> None:
    with open_db(config.paths.db_path) as connection:
        connection.execute(calibration_jobs.insert().values(
            job_id=f"sample-{prefix}", prefix=prefix, status="pending_review", lane="sample", action="sample",
            host_json="{}", policy_json="{}", sample_item_json="{}", created_at=at, updated_at=at, finished_at=at))
        connection.commit()


def _approved(config: MediaforceConfig, *, size_mode: str = "normalized", size_mb: float = 300.0, job_id: str = "sample-job") -> dict[str, Any]:
    policy = config.resolve_policy(APPROVED_SEASON)
    policy["video"].update({"compression_intent_schema_version": 1, "compression_intent": "balanced",
                            "compression_intent_source": "test", "compression_intent_confirmed": True})
    calibration: dict[str, Any] = {
        "mode": "sample", "job_id": job_id, "accepted_sample_job_id": "sample-job",
        "accepted_at": "2026-10-25T12:00:00+00:00", "policy": policy,
        "sample_item": {"resolved_policy": policy, "resolved_operator_intent": {"request": {
            "compression_intent": "balanced", "size_goal": {"mode": size_mode, "value_mb": size_mb, "reference_runtime_minutes": 45.0}}}},
    }
    calibration["accepted_policy_hash"] = calibration_policy_hash(calibration)
    return calibration


def _loader(folders: dict[str, dict[str, Any]], kinds: dict[str, str], asked: list[str] | None = None) -> KindAwareLoader:
    def kind_of(_config: MediaforceConfig, season: str) -> str | None:
        if asked is not None:
            asked.append(season)
        return kinds.get(season)

    return KindAwareLoader(lambda _config, prefix: folders.get(prefix), kind_of)


def test_only_a_current_live_action_approval_per_45_minutes_can_cover_a_kind(tmp_path: Path) -> None:
    config = _config(tmp_path)

    assert approve_kind(config, "unmeasured", APPROVED_SEASON, _approved(config), approved_at="now")["code"] == KIND_IS_ONE_TIME_CODE
    assert approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config, job_id="resampled"),
                        approved_at="now")["code"] == APPROVAL_NOT_CURRENT_CODE
    assert approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config, size_mode="absolute"),
                        approved_at="now")["code"] == SIZE_GOAL_NOT_SCALABLE_CODE
    assert load_kind_approval(config, LIVE_ACTION) is None

    assert approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="now")["ok"]
    saved = load_kind_approval(config, LIVE_ACTION)
    assert saved is not None and saved["from_prefix"] == APPROVED_SEASON
    assert stop_kind_approval(config, LIVE_ACTION) and load_kind_approval(config, LIVE_ACTION) is None


@pytest.mark.parametrize("saved", [("darker",), ("bright",), ("darker", "bright"), ("unapproved darker", "bright"), ("unapproved darker",)])
def test_darker_and_bright_approvals_become_the_live_action_approval_once_and_unchanged(tmp_path: Path, saved: tuple[str, ...]) -> None:
    config = _config(tmp_path)
    show = "tv/Big Brother (US)"
    old: dict[str, dict[str, Any]] = {}
    for entry in saved:
        side = entry.split()[-1]
        calibration = _approved_on(config, f"{APPROVED_SEASON if side == 'darker' else show + '/Season 20'}/e01.mkv")
        calibration["accepted_sample_job_id"] = calibration["job_id"] = f"{side}-sample"
        if entry.startswith("unapproved"):
            calibration = {key: value for key, value in calibration.items() if not key.startswith("accepted_")}
        old[side] = {**calibration, "kind": f"{side}_live_action", "from_prefix": APPROVED_SEASON if side == "darker" else show,
                     "kind_approved_at": f"2026-10-3{len(old)}T14:07:17+00:00"}
        path = config.paths.web_state_dir / "kinds" / f"{side}_live_action.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(old[side]))
    expected = next((old[side] for side in ("darker", "bright") if side in old and "accepted_at" in old[side]), None)

    migrate_kind_approvals(config)
    first = load_kind_approval(config, LIVE_ACTION)
    migrate_kind_approvals(config)

    assert sorted(path.name for path in (config.paths.web_state_dir / "kinds").iterdir()) == (["live_action.json"] if expected else [])
    assert load_kind_approval(config, LIVE_ACTION) == first == (None if expected is None else {**expected, "kind": LIVE_ACTION})
    if expected is not None:
        # The same approval: it stays current and runs queued under it still publish.
        approval = effective_production_approval(config, EPISODE, _loader({}, {SEASON: LIVE_ACTION}))
        assert approval is not None and approval.current and approval.kind == LIVE_ACTION
        assert approval.contract == production_approval_contract(expected)
    # A show with its own approval keeps it, whichever look its seasons now follow.
    own = effective_production_approval(config, f"{show}/Season 21/e01.mkv",
                                        _loader({show: _approved_on(config, f"{show}/Season 20/e01.mkv")}, {f"{show}/Season 21": LIVE_ACTION}))
    assert own is not None and (own.source, own.prefix) == ("folder", show)


def test_a_never_sampled_season_of_an_approved_kind_is_governed_by_it(tmp_path: Path) -> None:
    config = _config(tmp_path)
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="now")
    load = _loader({}, {SEASON: LIVE_ACTION, OTHER_SEASON: "cartoon"})

    approval = effective_production_approval(config, EPISODE, load)
    assert approval is not None and approval.source == "kind" and approval.kind == LIVE_ACTION
    assert approval.prefix == SEASON and approval.current
    assert production_calibration(config, SEASON, load)[0] == SEASON
    assert effective_production_approval(config, f"{OTHER_SEASON}/Sitcom.S01E01.mkv", load) is None
    # A show folder is no season, so a kind never covers it as a whole.
    assert effective_production_approval(config, "tv/Thriller", load) is None


def test_a_folder_approval_comes_first_but_an_unapproved_sample_follows_its_kind(tmp_path: Path) -> None:
    config = _config(tmp_path)
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="2026-10-29T00:00:00+00:00")
    _finished_sample(config, SEASON)
    show_approval = _approved(config)
    show_approval["accepted_sample_job_id"] = show_approval["job_id"] = "show-sample"

    by_show = effective_production_approval(config, EPISODE, _loader({"tv/Thriller": show_approval}, {SEASON: LIVE_ACTION}))
    unapproved_own = {key: value for key, value in _approved(config, job_id="awaiting-review").items()
                      if not key.startswith("accepted_")}
    by_own_sample = _loader({SEASON: unapproved_own}, {SEASON: LIVE_ACTION})

    assert by_show is not None and by_show.source == "folder" and by_show.prefix == "tv/Thriller"
    inherited = effective_production_approval(config, EPISODE, by_own_sample)
    assert inherited is not None and inherited.kind == LIVE_ACTION
    assert production_calibration(config, SEASON, by_own_sample) == (SEASON, inherited.calibration)
    assert by_own_sample(config, SEASON) == unapproved_own


@pytest.mark.parametrize(("scope", "missing", "size_mode"), [
    (SEASON, False, None), (SEASON, True, "absolute"), (SEASON, True, None),
    (SEASON, True, "legacy"), ("tv/Thriller", True, None),
])
def test_only_a_missing_sample_without_a_folder_size_queues_the_replacement_under_its_look(
        tmp_path: Path, scope: str, missing: bool, size_mode: str | None,
) -> None:
    config = _config(tmp_path)
    original = f"{SEASON}/original.mkv"
    sampled = _waiting_episode(config, original, 4_000)
    replacement = _waiting_episode(config, EPISODE, 8_000)
    folder = _approved(config)
    folder["sample_item"] = {"library_item_id": sampled, "rel_path": original}
    video = folder["policy"]["video"]
    video.clear()
    if size_mode == "absolute":
        video.update({"size_goal_mode": size_mode, "target_size_mb": 420})
    elif size_mode == "legacy":
        config.raw["video"].update({"target_size_mb": 420, "target_runtime_minutes": 45})
        video.update(config.raw["video"])
    folder["accepted_policy_hash"] = calibration_policy_hash(folder)
    shared = _approved(config)
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, shared, approved_at="2026-10-29T00:00:00+00:00")
    if missing:
        with open_db(config.paths.db_path) as connection:
            connection.execute(library_items.update().where(library_items.c.id == sampled).values(missing_since="2026-11-01"))
    load = _loader({scope: folder}, {SEASON: LIVE_ACTION})
    if not missing or size_mode == "absolute":
        assert production_calibration(config, EPISODE, load) == (scope, folder)
        approval = effective_production_approval(config, EPISODE, load)
        assert approval is not None and approval.calibration == folder
        return
    result, manifests = _queue(config, SEASON, load, only_library_item_ids=[replacement])
    assert result["ok"], result
    assert manifests[0]["selection"]["production_approval_kind"] == LIVE_ACTION
    assert manifests[0]["selection"]["production_approval_contract"] == production_approval_contract(shared)
    assert [item["library_item_id"] for item in manifests[0]["items"]] == [replacement]
    assert production_approval_matches(effective_production_approval(config, EPISODE, load), manifests[0], manifests[0]["items"][0])


def test_no_seasons_kind_is_read_until_a_kind_is_approved(tmp_path: Path) -> None:
    config = _config(tmp_path)
    asked: list[str] = []

    assert effective_production_approval(config, EPISODE, _loader({}, {SEASON: LIVE_ACTION}, asked)) is None
    assert asked == []



def test_a_kinds_approval_is_never_saved_as_a_folders_own(tmp_path: Path) -> None:
    config = _config(tmp_path)
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="now")
    kind_copy = load_kind_approval(config, LIVE_ACTION)
    assert kind_copy is not None

    with pytest.raises(ValueError):
        save_calibration_state(tmp_path / "season.json", kind_copy, calibration_draft_hash=lambda _payload: "hash")
    assert not (tmp_path / "season.json").exists()


def _insert_episode(config: MediaforceConfig) -> int:
    return _waiting_episode(config, EPISODE, 1_000_000_000)


def _queue(
        config: MediaforceConfig, prefix: str, load: KindAwareLoader, *, only_library_item_ids: Collection[int] | None = None,
        persist_jobs: bool = False, season_redo: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    item_ids = [_insert_episode(config)] if only_library_item_ids is None else list(only_library_item_ids)
    manifests: list[dict[str, Any]] = []

    def create_manifest(connection: DBClient, manifest_config: MediaforceConfig, **kwargs: Any) -> tuple[dict[str, Any], Path]:
        included = kwargs.get("include_library_item_ids", item_ids)
        items = connection.execute(library_items.select().where(library_items.c.id.in_(included))).mappings().all()
        manifest = {"items": [{"library_item_id": item["id"], "rel_path": item["rel_path"],
                               "resolved_policy": manifest_config.resolve_policy(item["rel_path"])} for item in items]}
        manifests.append(manifest)
        return manifest, config.paths.run_manifest_dir / "run.json"

    def cadence_clears(*_args: object, library_item_ids: list[int], **_kwargs: object) -> CadenceQueuePartition:
        return CadenceQueuePartition(frozenset(library_item_ids), frozenset(), frozenset(), frozenset(), frozenset(), None, {})

    with patch("mediaforce.web.runtime.folder_actions.create_folder_manifest", side_effect=create_manifest), \
            patch("mediaforce.web.runtime.folder_actions.cadence_queue_partition", side_effect=cadence_clears), \
            patch("mediaforce.web.runtime.folder_actions.load_config", side_effect=lambda _path: _config(config.paths.project_root)):
        try:
            result = queue_folder_encode_action(
                config, prefix, "", False, now_iso=lambda: "2026-10-26T00:00:00+00:00",
                only_library_item_ids=only_library_item_ids, season_redo=season_redo,
                load_job_state=lambda *_args: None, load_calibration_state=load, review_gate=review_gate,
                upsert_override=upsert_runtime_folder_policy_override, load_active_encode_job_for_prefix_fn=lambda *_args: None,
                clear_terminal_encode_jobs_for_prefix_fn=clear_terminal_encode_jobs_for_prefix if persist_jobs else lambda *_args: None,
                prepare_terminal_encode_job_for_requeue_fn=lambda *_args: None,
                save_encode_job=save_encode_job if persist_jobs else lambda *_args: None,
                load_advice_state=lambda *_args: {}, reserve_preflight=lambda *_args: ReservePreflight(True, None, {}),
            )
        finally:
            reset_engine_cache()
    return result, manifests


def test_a_never_sampled_season_of_an_approved_kind_is_queued_under_it(tmp_path: Path) -> None:
    config = _config(tmp_path)
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="now")
    load = _loader({}, {SEASON: LIVE_ACTION})

    result, manifests = _queue(config, SEASON, load)

    assert result["ok"], result
    manifest = manifests[0]
    item = manifest["items"][0]
    assert manifest["selection"]["production_approval_kind"] == LIVE_ACTION
    assert item["production_approval"] == {"source": "kind", "prefix": SEASON, "kind": LIVE_ACTION}
    assert production_approval_matches(effective_production_approval(config, EPISODE, load), manifest, item)


@pytest.mark.parametrize("keep", [False, True])
def test_a_kinds_approval_says_once_whether_4k_stays_4k(tmp_path: Path, keep: bool) -> None:
    config = _config(tmp_path)
    config.raw["video"].update({"max_height": 1080, "resolution_intent_mode": "max_height"})
    # The approved show's sample kept its original's height, which for its 1080p original was the same thing.
    calibration = _approved(config)
    calibration["policy"]["video"].update({"max_height": 0, "resolution_intent_mode": "source"})
    calibration["accepted_policy_hash"] = calibration_policy_hash(calibration)
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, calibration, approved_at="now")
    first = production_approval_contract(load_kind_approval(config, LIVE_ACTION) or {})
    assert choose_kind_picture_height(config, LIVE_ACTION, keep_full_height=keep)
    assert not choose_kind_picture_height(config, "cartoon", keep_full_height=keep)

    result, manifests = _queue(config, SEASON, _loader({}, {SEASON: LIVE_ACTION}))

    assert result["ok"], result
    video = manifests[0]["items"][0]["resolved_policy"]["video"]
    assert (video["resolution_intent_mode"], video["max_height"]) == (("source", 0) if keep else ("max_height", 1080))
    # Keeping 4K changes what the files look like, so files made before the choice are made again.
    assert (production_approval_contract(load_kind_approval(config, LIVE_ACTION) or {}) != first) == keep
    # A folder's own approval already made its choice when its sample was made.
    assert with_kind_picture_height(calibration["policy"], calibration, config) == calibration["policy"]


@pytest.mark.parametrize("sample_height,kept_by_sample", [(2160, True), (2160, False), (1080, True)])
def test_a_kind_approved_from_a_sample_keeps_4k_only_when_the_watched_sample_did(
        tmp_path: Path, sample_height: int, kept_by_sample: bool,
) -> None:
    config = _config(tmp_path)
    config.raw["video"].update({"max_height": 1080, "resolution_intent_mode": "max_height"})
    calibration = _approved_on(config, f"{APPROVED_SEASON}/e01.mkv")
    calibration["sample_item"]["height"] = sample_height
    calibration["policy"]["video"].update({"max_height": 0, "resolution_intent_mode": "source"} if kept_by_sample
                                          else {"max_height": 1080, "resolution_intent_mode": "max_height"})
    calibration["accepted_policy_hash"] = calibration_policy_hash(calibration)
    keeps = sample_height == 2160 and kept_by_sample

    assert approve_kind_action(config, LIVE_ACTION, APPROVED_SEASON, load_calibration_state=_loader({APPROVED_SEASON: calibration}, {}),
                               kind_of=lambda *_args: LIVE_ACTION, approved_at="now")["ok"]
    result, manifests = _queue(config, SEASON, _loader({}, {SEASON: LIVE_ACTION}))
    with open_db(config.paths.db_path) as connection:
        facts = kinds_payload(connection, config, load_calibration_state=_loader({}, {}))

    assert result["ok"], result
    video = manifests[0]["items"][0]["resolved_policy"]["video"]
    # Every other season and movie the look covers is made the way the watched sample was, and the look says so.
    assert video["max_height"] == (0 if keeps else 1080)
    assert next(kind for kind in facts["kinds"] if kind["kind"] == LIVE_ACTION)["approval"]["keep_full_height"] == keeps


def test_a_season_outside_every_approved_kind_is_not_queued(tmp_path: Path) -> None:
    config = _config(tmp_path)
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="now")

    with pytest.raises(HTTPException):
        _queue(config, SEASON, _loader({}, {SEASON: "cartoon"}))


def _waiting_episode(config: MediaforceConfig, rel_path: str, size_bytes: int, *, status: str = "discovered") -> int:
    timestamp = datetime.now(tz=UTC).isoformat(timespec="seconds")
    with open_db(config.paths.db_path) as connection:
        result = connection.execute(library_items.insert().values(
            source_path=f"/media/{rel_path}", rel_path=rel_path, media_root=rel_path.split("/", 1)[0], parent_dir=rel_path.rsplit("/", 1)[0],
            file_name=Path(rel_path).name, container="mkv", size_bytes=size_bytes, mtime_ns=1, fingerprint=rel_path,
            duration_seconds=2_700.0, video_codec="h264", width=1920, height=1080, audio_summary_json="[]",
            subtitle_summary_json="[]", status=status, priority_score=50, recommendation="priority_encode",
            recommendation_reason="fixture", last_scan_id="scan", discovered_at=timestamp, last_seen_at=timestamp,
            updated_at=timestamp,
        ))
    return int(result.inserted_primary_key[0])


def _encode_job(
        config: MediaforceConfig, prefix: str, status: str, *, job_id: str | None = None, parent_job_id: str | None = None,
        terminal_reason: str | None = None, job_kind: str = "single", created_at: str = "2026-10-26T00:00:00+00:00",
) -> str:
    job_id = job_id or f"{prefix}-{status}"
    with open_db(config.paths.db_path) as connection:
        connection.execute(encode_jobs.insert().values(
            job_id=job_id, prefix=prefix, status=status, manifest_path="run.json", host_json="{}", job_kind=job_kind,
            parent_job_id=parent_job_id, terminal_reason=terminal_reason, created_at=created_at, updated_at=created_at,
        ))
    return job_id


def _next(config: MediaforceConfig, load: KindAwareLoader, *, now: float = 0.0, computers: Collection[dict[str, Any]] = ()) -> KindSeason | None:
    try:
        with open_db(config.paths.db_path) as connection:
            return next_kind_season(connection, config, load_calibration_state=load, now=now, computers=computers)
    finally:
        reset_engine_cache()


@pytest.mark.parametrize("availability", ["production", "browse_only"])
def test_movies_and_tv_share_one_size_order_excluding_extras_and_vr(tmp_path: Path, availability: str) -> None:
    config = _config(tmp_path)
    config.raw["media"]["libraries"] += [{"key": "movies", "path": str(tmp_path / "movies"), "type": "movie", "availability": availability},
                                         {"key": "other", "path": str(tmp_path / "other"), "type": "other", "availability": "production"}]
    config.raw["media"].update({"staging_root": str(tmp_path / "staging"), "output_container": "mkv"})
    title, solo = "movies/Heat (1995)", "movies/Solo.mkv"
    feature = _waiting_episode(config, f"{title}/Heat.mkv", 8_000)
    _waiting_episode(config, f"{title}/Featurettes/Making of.mkv", 90_000)
    loose = _waiting_episode(config, solo, 5_000)
    episode = _waiting_episode(config, EPISODE, 7_000)
    _waiting_episode(config, "other/VR/clip.mp4", 100_000)
    load = _loader({}, {title: LIVE_ACTION, solo: LIVE_ACTION, SEASON: LIVE_ACTION, "other/VR": LIVE_ACTION})
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="now")

    _encode_job(config, SEASON, "running")
    with open_db(config.paths.db_path) as connection:
        assert next_kind_season(connection, config, load_calibration_state=load, now=0, computers=[]) is None
        assert movie_queue_facts(connection, config, title, [feature], load, now=0)["waits"] == ["computer_capacity"]
        connection.execute(encode_jobs.update().values(status="completed"))

    offered = []
    while (chosen := _next(config, load)) is not None:
        offered.append((chosen.season, chosen.kind, chosen.files))
        record_kind_attempt(config, chosen, {"ok": True}, at=0.0)

    # Each movie title is offered like a season, largest first; its extras and VR & 3D never are, and a library that
    # is not set to compress offers nothing.
    tv = (SEASON, LIVE_ACTION, (episode,))
    assert offered == ([(title, LIVE_ACTION, (feature,)), tv, (solo, LIVE_ACTION, (loose,))] if availability == "production" else [tv])
    approval = effective_production_approval(config, f"{title}/Heat.mkv", load)
    assert approval is not None and approval.kind == LIVE_ACTION and approval.prefix == title
    assert effective_production_approval(config, f"{title}/Featurettes/Making of.mkv", load) is None
    assert effective_production_approval(config, "other/VR/clip.mp4", load) is None
    if availability == "production":
        result, manifests = _queue(config, title, load, only_library_item_ids=[feature])
        assert result["ok"], result
        assert manifests[0]["selection"]["production_approval_kind"] == LIVE_ACTION
        assert [item["library_item_id"] for item in manifests[0]["items"]] == [feature]


@pytest.mark.parametrize("availability", ["production", "browse_only"])
def test_a_movie_under_the_live_action_look_is_estimated_like_a_season_of_its_runtime(tmp_path: Path, availability: str) -> None:
    config = _config(tmp_path)
    config.raw["media"]["libraries"].append({"key": "movies", "path": str(tmp_path / "movies"), "type": "movie", "availability": availability})
    config.raw["media"].update({"staging_root": str(tmp_path / "staging"), "output_container": "mkv"})
    title = "movies/Heat (1995)"
    _waiting_episode(config, EPISODE, 2_000_000_000)
    _waiting_episode(config, f"{title}/Heat.mkv", 2_000_000_000)
    approval = _approved(config)
    approval["policy"]["video"].update({"size_goal_mode": "normalized", "target_size_mb": 300.0, "target_runtime_minutes": 45.0,
                                        "max_encoded_percent": 80.0})
    approval["accepted_policy_hash"] = calibration_policy_hash(approval)
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, approval, approved_at="now")
    load = _loader({}, {SEASON: LIVE_ACTION, title: LIVE_ACTION})

    with open_db(config.paths.db_path) as connection:
        cards = list_folder_cards(
            connection, config=config, minimum_recommended_savings_bytes=None,
            folder_group=lambda rel_path: (group, group, "", "Season") if (group := look_group(config.library_type_map, rel_path)) else None,
            age_days=lambda _path: 0.0, estimate_savings_bytes=lambda **_kwargs: 1,
            review_badge_for_prefix=lambda _prefix: {"label": None, "tone": None, "detail": None},
            include_lifecycle=False, include_workflow_states=False, approved_output_bytes=approved_output_sizes(config, load),
        )
    reset_engine_cache()

    estimates = {card.prefix: (card.estimated_savings_bytes, card.estimate_unavailable_count) for card in cards}
    season_estimate = estimates.pop(SEASON)
    assert season_estimate[0] > 0 and season_estimate[1] == 0
    # A movie in a library not set to compress is not waiting work, so it has no estimate at all.
    assert estimates == ({title: season_estimate} if availability == "production" else {})


@pytest.mark.parametrize("compressing", [False, True])
def test_a_library_not_set_to_compress_adds_nothing_to_a_looks_offers_counts_or_samples(tmp_path: Path, compressing: bool) -> None:
    config = _config(tmp_path)
    availability = "production" if compressing else "browse_only"
    config.raw["media"]["libraries"] += [
        {"key": "movies", "path": str(tmp_path / "movies"), "type": "movie", "availability": availability},
        {"key": "immersive", "path": str(tmp_path / "immersive"), "type": "other", "availability": availability},
        {"key": "kids", "path": str(tmp_path / "kids"), "type": "tv", "availability": availability},
        {"key": "shows", "path": str(tmp_path / "shows"), "type": "tv", "availability": availability},
    ]
    engine = create_engine("sqlite://")
    with engine.connect() as connection:
        metadata.create_all(connection)
        for measured in ("movies/Heat (1995)/Heat.mkv", "kids/Toons/Season 1/e00.mkv", "shows/Drama/Season 1/e00.mkv"):
            published = _content_item(connection, measured, status="promoted", codec="av1", current_dark=0.0)
            _admit_historical_original(connection, published, dark=0.5)
            _content_item(connection, measured.replace("e00", "e01").replace("Heat.mkv", "Heat - 4K.mkv"),
                          status="discovered", codec="h264", current_dark=0.0)
        connection.execute(series_metadata.insert().values(series_prefix="kids/Toons", tmdb_genres_json='["Animation"]', updated_at="now"))
        _save_probe(connection, "kids/Toons/Season 1", 91)
        connection.execute(series_metadata.insert().values(series_prefix="shows/Drama", tmdb_genres_json='["Drama"]', updated_at="now"))
        for path in ("movies/Unseen (2020)/Unseen.mkv", "shows/Unseen/Season 1/One.mkv", "immersive/Unseen/Film.mkv"):
            _content_item(connection, path, status="discovered", codec="h264", current_dark=0.0)
        facts = kinds_payload(connection, config, load_calibration_state=_loader({}, {}))
    engine.dispose()

    kinds = {kind["kind"]: kind for kind in facts["kinds"]}
    offered = {kind: [show["prefix"] for show in kinds[kind]["shows"]] for kind in kinds}
    assert offered == ({LIVE_ACTION: ["movies/Heat (1995)", "shows/Drama"], "cartoon": ["kids/Toons"]} if compressing
                       else {LIVE_ACTION: [], "cartoon": []})
    assert all((kinds[kind]["seasons"] > 0) == compressing and (kinds[kind]["waiting_bytes"] > 0) == compressing
               and kinds[kind]["needs_you"] == compressing for kind in kinds)
    unmeasured = {row["season"]: row["media_type"] for row in facts["left_out"]}
    assert unmeasured == ({"movies/Unseen (2020)": "movie", "shows/Unseen/Season 1": "tv"} if compressing else {})
    # No show of a library that is not compressing can become a look's sample.
    cards = [{"prefix": prefix, "page_state": {"key": "needs_test"}}
             for prefix in ("movies/Heat (1995)", "kids/Toons/Season 1", "shows/Drama/Season 1")]
    assert bool(any(kind_sample_candidates(facts["kinds"], cards).values())) == compressing


def test_seasons_a_kind_covers_are_offered_one_at_a_time_largest_first(tmp_path: Path) -> None:
    config = _config(tmp_path)
    small, large, own = "tv/Small/Season 1", "tv/Large/Season 1", "tv/Own/Season 1"
    for season, size in ((small, 1_000), (large, 9_000), (own, 50_000)):
        _waiting_episode(config, f"{season}/e01.mkv", size)
    _waiting_episode(config, f"{small}/e02.mkv", 20_000, status="promoted")
    _finished_sample(config, own)
    own_sample = {key: value for key, value in _approved(config).items() if not key.startswith("accepted_")}
    load = _loader({own: own_sample}, {small: LIVE_ACTION, large: LIVE_ACTION, own: LIVE_ACTION})

    assert _next(config, load) is None
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="2026-10-29T00:00:00+00:00")
    from mediaforce.ops.controller_deploy import _write_intent, _end_intent

    _write_intent(config.paths.db_path.parent, {"phase": "starting", "to": "2"})
    assert _next(config, load) is None
    _end_intent(config.paths.db_path.parent)
    first = _next(config, load)
    assert first is not None and (first.season, first.kind, first.waiting_bytes) == (own, LIVE_ACTION, 50_000)
    record_kind_attempt(config, first, {"ok": True}, at=0.0)
    second = _next(config, load)
    assert second is not None and second.season == large
    # A wait for the queue to settle is no attempt, so the season is offered again.
    record_kind_attempt(config, second, {"ok": False, "code": KIND_QUEUE_WAITS_CODE}, at=0.0)
    assert _next(config, load) == second
    record_kind_attempt(config, second, {"ok": True}, at=0.0)
    third = _next(config, load)
    assert third is not None and third.season == small
    record_kind_attempt(config, third, {"ok": True}, at=0.0)
    assert _next(config, load) is None


def test_a_refused_season_is_tried_again_later_or_when_its_files_change(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _waiting_episode(config, EPISODE, 1_000)
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="now")
    load = _loader({}, {SEASON: LIVE_ACTION})
    chosen = _next(config, load)
    assert chosen is not None

    message = "Not enough free space."
    record_kind_attempt(config, chosen, {"ok": False, "message": message}, at=0.0)
    with open_db(config.paths.db_path) as connection:
        assert movie_queue_facts(connection, config, SEASON, chosen.files, load, now=1)["refusal"] == {"message": message}
        assert movie_queue_facts(connection, config, SEASON, chosen.files, load, now=KIND_RETRY_SECONDS + 1)["refusal"] is None
    assert _next(config, load, now=3600.0) is None
    assert _next(config, load, now=KIND_RETRY_SECONDS + 1) == chosen
    record_kind_attempt(config, chosen, {"ok": True}, at=0.0)
    _waiting_episode(config, f"{SEASON}/Thriller.S02E02.mkv", 2_000)
    again = _next(config, load)
    assert again is not None and again.season == SEASON and again.files != chosen.files


def test_no_season_is_offered_while_paused_without_a_free_computer_or_left_with_the_director(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _waiting_episode(config, EPISODE, 1_000)
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="now")
    load = _loader({}, {SEASON: LIVE_ACTION})

    with open_db(config.paths.db_path) as connection:
        save_queue_state(connection, {"queue_name": DEFAULT_QUEUE_NAME, "is_paused": True, "updated_at": "now"})
        assert background_queue_blocker(connection, config, SEASON, library_item_ids=[], computers=[]) == {"ok": False, "code": KIND_QUEUE_WAITS_CODE}
    assert _next(config, load) is None
    with open_db(config.paths.db_path) as connection:
        save_queue_state(connection, {"queue_name": DEFAULT_QUEUE_NAME, "is_paused": False, "updated_at": "now"})
    _encode_job(config, OTHER_SEASON, "running")
    assert _next(config, load) is None
    with open_db(config.paths.db_path) as connection:
        connection.execute(encode_jobs.update().values(status="completed"))
        assert background_queue_blocker(connection, config, SEASON, library_item_ids=[], computers=[]) is None
    _encode_job(config, SEASON, "needs_attention")
    assert _next(config, load) is None
    with open_db(config.paths.db_path) as connection:
        connection.execute(encode_jobs.delete().where(encode_jobs.c.prefix == SEASON))
    offered = _next(config, load)
    assert offered is not None and offered.season == SEASON
    reset_engine_cache()


def test_the_kinds_facts_say_what_each_kind_covers_and_how_it_is_decided(tmp_path: Path) -> None:
    config = _config(tmp_path)
    engine = create_engine("sqlite://")
    with engine.connect() as connection:
        metadata.create_all(connection)
        published = _content_item(connection, "tv/Drama/Season 1/e01.mkv", status="promoted", codec="av1", current_dark=0.0)
        _admit_historical_original(connection, published, dark=0.5)
        _content_item(connection, "tv/Drama/Season 1/e02.mkv", status="discovered", codec="h264", current_dark=0.0)
        _content_item(connection, "tv/Fresh/Season 1/e01.mkv", status="discovered", codec="h264", current_dark=0.5)
        connection.execute(series_metadata.insert().values(series_prefix="tv/Drama", tmdb_genres_json='["Drama"]',
                                                           updated_at="now"))
        approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="2026-10-26T01:00:00+00:00")

        asked: list[str] = []
        facts = kinds_payload(connection, config, load_calibration_state=_loader({}, {"tv/Fresh/Season 1": LIVE_ACTION}, asked))
    engine.dispose()

    # Only folder approvals are counted, so the page never works out a season's kind just to skip it.
    assert asked == []
    kinds = {kind["kind"]: kind for kind in facts["kinds"]}
    assert kinds[LIVE_ACTION]["shows"] == [{"prefix": "tv/Drama", "media_type": "tv", "seasons": 1, "waiting_bytes": 1000,
                                       "sample_season": APPROVED_SEASON}]
    assert kinds[LIVE_ACTION]["sample_season"] is None
    assert kinds[LIVE_ACTION]["settings"] == []
    assert kinds[LIVE_ACTION]["approval"] == {"from_prefix": APPROVED_SEASON, "approved_at": "2026-10-26T01:00:00+00:00",
                                         "keep_full_height": False, "size_goal_mode": "normalized", "size_goal_mb": 300.0, "library_item_id": None, "sample_moments": []}
    assert kinds["cartoon"]["approval"] is None and not kinds["cartoon"]["one_time"]
    assert facts["unmeasured_seasons"] == 1
    assert facts["left_out"] == [{"season": "tv/Fresh/Season 1", "media_type": "tv", "kind": "unmeasured", "waiting_bytes": 1000}]


def test_a_kind_offers_each_shows_biggest_season_to_sample_and_names_the_one_being_made(tmp_path: Path) -> None:
    config = _config(tmp_path)
    engine = create_engine("sqlite://")
    with engine.connect() as connection:
        metadata.create_all(connection)
        # Each season is measured from a published episode's original; the rest of its files wait.
        for measured, waiting in [("tv/Drama/Season 1", 1), ("tv/Drama/Season 2", 2), ("tv/Crime/Season 1", 1),
                                  ("tv/Crime/Season 2", 1)]:
            published = _content_item(connection, f"{measured}/e00.mkv", status="promoted", codec="av1", current_dark=0.0)
            _admit_historical_original(connection, published, dark=0.5)
            for episode in range(1, waiting + 1):
                _content_item(connection, f"{measured}/e0{episode}.mkv", status="discovered", codec="h264", current_dark=0.0)
        for show in ["tv/Drama", "tv/Crime"]:
            connection.execute(series_metadata.insert().values(series_prefix=show, tmdb_genres_json='["Drama"]',
                                                               updated_at="now"))
        folders: dict[str, dict[str, Any]] = {}
        load = _loader(folders, {})

        def kind_facts() -> dict[str, Any]:
            facts = kinds_payload(connection, config, load_calibration_state=load)
            return next(kind for kind in facts["kinds"] if kind["kind"] == LIVE_ACTION)

        def sample_job(season: str, status: str, created_at: str, lane: str = "sample") -> None:
            connection.execute(calibration_jobs.insert().values(
                job_id=f"{season}-{created_at}", prefix=season, status=status, lane=lane, action="sample",
                host_json="{}", policy_json="{}", sample_item_json="{}", created_at=created_at, updated_at=created_at))

        before = kind_facts()
        sample_job("tv/Crime/Season 1", "running", "2026-10-26T01:00:00+00:00", lane="full")
        folders["tv/Drama/Season 1"] = _approved_on(config, "tv/Drama/Season 1/e00.mkv")
        sample_job("tv/Drama/Season 1", "completed", "2026-10-26T02:00:00+00:00")
        settled = kind_facts()
        sample_job("tv/Crime/Season 2", "pending_review", "2026-10-26T03:00:00+00:00")
        sample_job("tv/Drama/Season 2", "running", "2026-10-26T04:00:00+00:00")
        making = kind_facts()
        sample_job("tv/Drama/Season 2", "failed", "2026-10-26T05:00:00+00:00")
        failed = kind_facts()
    engine.dispose()

    assert [(show["prefix"], show["sample_season"]) for show in before["shows"]] == [
        ("tv/Drama", "tv/Drama/Season 2"), ("tv/Crime", "tv/Crime/Season 1")]
    assert before["sample_season"] is None
    assert settled["sample_season"] == "tv/Drama/Season 1"
    assert making["sample_season"] == failed["sample_season"] == settled["sample_season"]


def _keep_original_backup(connection: Any, item_id: int) -> None:
    connection.execute(staged_artifacts.insert().values(
        library_item_id=item_id, staging_path=f"/staging/{item_id}.mkv", promoted_at="2026-10-25T00:00:00+00:00",
        archived_source_path=f"/archive/{item_id}.mkv", updated_at="2026-10-25T00:00:00+00:00"))


def test_an_approved_show_of_the_kind_lends_its_setting_with_an_episode_to_watch_it_on(tmp_path: Path) -> None:
    config = _config(tmp_path)
    engine = create_engine("sqlite://")
    with engine.connect() as connection:
        metadata.create_all(connection)
        # Drama's Season 1 was sampled, approved and published; Thriller has its own approval but no backup kept.
        published = _content_item(connection, f"{APPROVED_SEASON}/e01.mkv", status="promoted", codec="av1", current_dark=0.5)
        _admit_historical_original(connection, published, dark=0.5)
        _keep_original_backup(connection, published)
        thriller = _content_item(connection, EPISODE, status="promoted", codec="av1", current_dark=0.5)
        _admit_historical_original(connection, thriller, dark=0.5)
        # Thriller's show approval was sampled on a live action season; its unmeasured Season 3 has its own approval
        # and the only kept episode, which never stands for the show's setting.
        own_season = "tv/Thriller/Season 3"
        kept = _content_item(connection, f"{own_season}/e01.mkv", status="promoted", codec="av1", current_dark=0.0)
        _keep_original_backup(connection, kept)
        for show in ("tv/Drama", "tv/Thriller"):
            connection.execute(series_metadata.insert().values(
                series_prefix=show, tmdb_genres_json='["Drama"]', updated_at="now"))
        approved = {APPROVED_SEASON: _approved_on(config, f"{APPROVED_SEASON}/e01.mkv"),
                    "tv/Thriller": _approved_on(config, EPISODE), own_season: _approved_on(config, f"{own_season}/e01.mkv")}
        kinds = {APPROVED_SEASON: LIVE_ACTION, SEASON: LIVE_ACTION}

        def facts_with(folders: dict[str, dict[str, Any]]) -> dict[str, Any]:
            facts = kinds_payload(connection, config, load_calibration_state=_loader(folders, kinds))
            return {kind["kind"]: kind for kind in facts["kinds"]}

        lent = facts_with(approved)
        per_episode = {prefix: _approved_on(config, f"{prefix}/e01.mkv") for prefix in approved}
        for calibration in per_episode.values():
            calibration["sample_item"]["resolved_operator_intent"]["request"]["size_goal"]["mode"] = "absolute"
            calibration["accepted_policy_hash"] = calibration_policy_hash(calibration)
        not_lent = facts_with(per_episode)
    engine.dispose()

    # The show with an episode to watch comes first.
    assert lent[LIVE_ACTION]["settings"] == [
        {"show": "tv/Drama", "from_prefix": APPROVED_SEASON, "size_goal_mode": "normalized", "size_goal_mb": 300.0,
         "library_item_id": published},
        {"show": "tv/Thriller", "from_prefix": "tv/Thriller", "size_goal_mode": "normalized", "size_goal_mb": 300.0,
         "library_item_id": None},
    ]
    # A size per episode cannot cover a kind, so the page never offers it.
    assert not_lent[LIVE_ACTION]["settings"] == []


def _approved_on(config: MediaforceConfig, sample_path: str | None, *, size_mb: float = 300.0) -> dict[str, Any]:
    calibration = _approved(config, size_mb=size_mb)
    if sample_path is not None:
        calibration["sample_item"]["rel_path"] = sample_path
    return calibration


def test_only_a_folders_own_approval_sampled_on_that_kind_extends_to_it(tmp_path: Path) -> None:
    config = _config(tmp_path)
    toon_season, live_season = "tv/Show/Season 1", "tv/Show/Season 2"
    kinds = {APPROVED_SEASON: LIVE_ACTION, SEASON: LIVE_ACTION, OTHER_SEASON: "cartoon", toon_season: "cartoon",
             live_season: LIVE_ACTION}

    def extend(kind: str, prefix: str, approved: dict[str, dict[str, Any]]) -> dict[str, Any]:
        return approve_kind_action(config, kind, prefix, load_calibration_state=_loader(approved, kinds),
                                   kind_of=lambda _config, season: kinds.get(season), approved_at="now")

    live_sample = {APPROVED_SEASON: _approved_on(config, f"{APPROVED_SEASON}/e01.mkv")}
    toon_sample = {OTHER_SEASON: _approved_on(config, f"{OTHER_SEASON}/e01.mkv")}
    # A show approved on its cartoon season does not become live action's, whichever season is named.
    show_on_toon = {"tv/Show": _approved_on(config, f"{toon_season}/e01.mkv")}
    assert extend(LIVE_ACTION, live_season, show_on_toon)["code"] == SOURCE_KIND_DIFFERS_CODE
    assert extend(LIVE_ACTION, OTHER_SEASON, toon_sample)["code"] == SOURCE_KIND_DIFFERS_CODE
    assert extend("cartoon", OTHER_SEASON, toon_sample)["code"] == "sample_changed"
    assert extend(LIVE_ACTION, APPROVED_SEASON, {APPROVED_SEASON: _approved_on(config, None)})["code"] == SOURCE_KIND_DIFFERS_CODE
    assert load_kind_approval(config, LIVE_ACTION) is None
    assert extend(LIVE_ACTION, f"{APPROVED_SEASON}/e01.mkv", live_sample)["ok"]
    assert extend(LIVE_ACTION, SEASON, live_sample)["code"] == NO_FOLDER_APPROVAL_CODE
    assert extend(LIVE_ACTION, OTHER_SEASON, {})["code"] == NO_FOLDER_APPROVAL_CODE


def test_stopping_touches_only_a_kinds_approval(tmp_path: Path) -> None:
    config = _config(tmp_path)
    attempts = config.paths.web_state_dir / "kinds" / "attempts.json"
    attempts.parent.mkdir(parents=True)
    attempts.write_text("{}")

    assert not stop_kind_approval(config, "attempts")
    assert attempts.exists()


def test_a_seasons_page_state_says_which_approval_governs_it(tmp_path: Path) -> None:
    config = _config(tmp_path)
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="now")
    approval = effective_production_approval(config, SEASON, _loader({}, {SEASON: LIVE_ACTION}))

    state = decide_page_state(PageStateFacts(prefix=SEASON, workflow=None, encode_job=None, sample_job=None,
                                             calibration=None, approval=approval)).to_payload()

    assert (state["approval_source"], state["approval_kind"]) == ("kind", LIVE_ACTION)


def test_the_kind_routes_report_refusals_as_conflicts() -> None:
    app = FastAPI()
    calls: list[tuple[str, ...]] = []
    register_app_window_routes(
        app, main_window_payload=dict,
        sample_payload=lambda _prefix: None, approve_sample_action=lambda *_args: {}, make_sample_action=lambda *_args: {},
        compress_season_action=lambda _prefix: {},
        approve_kind_action=lambda kind, prefix: calls.append((kind, prefix)) or {"ok": kind == LIVE_ACTION, "code": "x"},
        stop_kind_action=lambda kind: calls.append((kind,)) or {"ok": True},
    )
    approve = _route_endpoint(app, "/api/app/kinds/{kind}/approve", "POST")

    assert asyncio.run(approve(LIVE_ACTION, _json_request({"from_prefix": "/tv/Drama/"}))).status_code == 200
    assert asyncio.run(approve("cartoon", _json_request({"from_prefix": "tv/Toon"}))).status_code == 409
    assert _route_endpoint(app, "/api/app/kinds/{kind}/stop", "POST")(LIVE_ACTION).status_code == 200
    assert calls == [(LIVE_ACTION, "tv/Drama"), ("cartoon", "tv/Toon"), (LIVE_ACTION,)]


@pytest.mark.parametrize("scope", [SEASON, "tv/Thriller"])
def test_a_current_folder_approval_automatically_offers_its_waiting_season(tmp_path: Path, scope: str) -> None:
    config = _config(tmp_path)
    _waiting_episode(config, EPISODE, 1_000)
    load = _loader({scope: _approved(config)}, {})

    chosen = _next(config, load)

    assert chosen is not None and chosen.season == SEASON and chosen.kind is None
    record_kind_attempt(config, chosen, {"ok": True}, at=0.0)
    assert _next(config, load) is None


@pytest.mark.parametrize("state", ["unapproved", "stale", "paused", "active"])
def test_automatic_folder_admission_preserves_approval_and_queue_guards(tmp_path: Path, state: str) -> None:
    config = _config(tmp_path)
    _waiting_episode(config, EPISODE, 1_000)
    approval = _approved(config)
    if state == "unapproved":
        approval = {key: value for key, value in approval.items() if not key.startswith("accepted_")}
    if state == "stale":
        approval["policy"]["video"]["preset"] = 3
    if state == "paused":
        with open_db(config.paths.db_path) as connection:
            save_queue_state(connection, {"queue_name": DEFAULT_QUEUE_NAME, "is_paused": True, "updated_at": "now"})
    if state == "active":
        _encode_job(config, OTHER_SEASON, "running")

    assert _next(config, _loader({SEASON: approval}, {})) is None


@pytest.mark.parametrize("scope", [SEASON, "tv/Thriller", "tv", ""])
def test_automatic_admission_respects_a_stop_on_its_containing_scope(tmp_path: Path, scope: str) -> None:
    config = _config(tmp_path)
    _waiting_episode(config, EPISODE, 1_000)
    _encode_job(config, scope, "stopped")

    assert _next(config, _loader({SEASON: _approved(config)}, {})) is None


def test_a_new_season_sample_waits_for_review_instead_of_retrying_the_show_approval(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _waiting_episode(config, EPISODE, 1_000)
    pending = {key: value for key, value in _approved(config).items() if not key.startswith("accepted_")}

    assert _next(config, _loader({"tv/Thriller": _approved(config), SEASON: pending}, {})) is None



def _stored_folder_run(
        config: MediaforceConfig, prefix: str, items: dict[int, str], outcomes: dict[int, tuple[str, str | None]], *,
        name: str = "old", created_at: str = "2026-10-26T00:00:00+00:00",
) -> dict[int, str]:
    config.paths.run_manifest_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = config.paths.run_manifest_dir / f"{name}.json"
    manifest_path.write_text(json.dumps({"items": [{"library_item_id": item_id, "rel_path": rel_path}
                                                for item_id, rel_path in items.items()]}))
    parent = _encode_job(config, prefix, "needs_attention", job_id=name, job_kind="folder", created_at=created_at)
    children: dict[int, str] = {}
    for index, item_id in enumerate(items):
        status, reason = outcomes.get(item_id, ("completed", None))
        child = _encode_job(config, prefix, status, job_id=f"{name}-{item_id}", parent_job_id=parent,
                            job_kind="shard", terminal_reason=reason, created_at=created_at)
        children[item_id] = child
        with open_db(config.paths.db_path) as connection:
            connection.execute(encode_jobs.update().where(encode_jobs.c.job_id == child).values(
                manifest_path=str(manifest_path), manifest_indexes_json=json.dumps([index]),
            ))
    with open_db(config.paths.db_path) as connection:
        connection.execute(encode_jobs.update().where(encode_jobs.c.job_id == parent).values(manifest_path=str(manifest_path)))
    return children


def _displayed_episode(config: MediaforceConfig, item_id: int, path: str) -> dict[str, Any]:
    with open_db(config.paths.db_path) as connection:
        workflow = build_folder_workflow_state(connection, path, library_types=config.library_type_map)
        [episode] = load_season_episode_progress(connection, [item for item in workflow.items if item.item_id == item_id], config=config)
    return episode


@pytest.mark.parametrize("checked_state", ["size_held", "failed", "publish_failed", "kept_original"])
@pytest.mark.parametrize("current_status,older_writer", [("needs_attention", False), ("needs_attention", True), ("completed", True)])
def test_checked_copy_or_keep_supersedes_its_run_but_not_an_independent_writer(
        tmp_path: Path, checked_state: str, current_status: str, older_writer: bool,
) -> None:
    config = _config(tmp_path)
    item_id = _waiting_episode(config, EPISODE, 1_000, status="discovered" if checked_state == "kept_original" else "encoded")
    if older_writer:
        _stored_folder_run(config, SEASON, {item_id: EPISODE}, {item_id: ("stopped", CONTROLLER_RESTART_STOP_REASON)},
                           name="earlier-writer")
    children = _stored_folder_run(config, SEASON, {item_id: EPISODE}, {item_id: (current_status, None)},
                                  name="current", created_at="2026-10-27T00:00:00+00:00")
    with open_db(config.paths.db_path) as connection:
        connection.execute(encode_jobs.update().where(encode_jobs.c.job_id == children[item_id]).values(
            progress_json=json.dumps({"failure_analysis": {"kind": "final_size_target_miss"}})))
        if checked_state == "kept_original":
            connection.execute(motion_keep_decisions.insert().values(
                library_item_id=item_id, source_fingerprint=EPISODE, reason_code="mixed_motion", prefix=SEASON, kept_at="now"))
        else:
            validation: dict[str, Any] = {"passed": False, "checks": [{"passed": False, "message": "The copy did not decode."}]}
            if checked_state == "size_held":
                validation.update(checks=[{"passed": False, "message": FAR_BELOW_PREDICTION_CHECK}], size_prediction={"held": True})
            elif checked_state == "publish_failed":
                validation = {"passed": True, "automatic_publish": {"state": "failed", "error": "ValueError"}}
            connection.execute(staged_artifacts.insert().values(
                library_item_id=item_id, staging_path="checked.mkv", validation_json=json.dumps(validation), updated_at="now"))

    episode = _displayed_episode(config, item_id, EPISODE)

    assert episode["stage"] == ("kept_original" if checked_state == "kept_original" else "needs_you")
    assert [reason["code"] for reason in episode["additional_wait_reasons"]] == (["restart_stopped"] if older_writer else [])


@pytest.mark.parametrize("scope", [SEASON, "tv/Thriller", "tv", ""])
@pytest.mark.parametrize("status,reason", [
    ("needs_attention", None), ("failed", None), ("stopped", CONTROLLER_RESTART_STOP_REASON), ("stopped", None),
])
def test_a_problem_file_stays_held_while_other_files_and_seasons_are_offered(
        tmp_path: Path, scope: str, status: str, reason: str | None,
) -> None:
    config = _config(tmp_path)
    problem = _waiting_episode(config, EPISODE, 1_000)
    sibling_path = f"{SEASON}/e02.mkv"
    sibling = _waiting_episode(config, sibling_path, 100)
    elsewhere_path = f"{OTHER_SEASON}/e01.mkv"
    elsewhere = _waiting_episode(config, elsewhere_path, 10)
    _stored_folder_run(config, scope, {problem: EPISODE, sibling: sibling_path}, {problem: (status, reason)})
    load = _loader({SEASON: _approved(config), OTHER_SEASON: _approved(config)}, {})

    chosen = _next(config, load)

    assert chosen is not None and chosen.season == SEASON and chosen.files == (sibling,) and chosen.waiting_bytes == 100
    record_kind_attempt(config, chosen, {"ok": True}, at=0.0)
    next_season = _next(config, load)
    assert next_season is not None and next_season.files == (elsewhere,)


def test_a_newer_completion_only_settles_the_same_files_old_question(tmp_path: Path) -> None:
    config = _config(tmp_path)
    problem = _waiting_episode(config, EPISODE, 1_000)
    sibling_path = f"{SEASON}/e02.mkv"
    sibling = _waiting_episode(config, sibling_path, 100)
    _stored_folder_run(config, "tv/Thriller", {problem: EPISODE, sibling: sibling_path},
                       {problem: ("needs_attention", None)})
    _stored_folder_run(config, "tv/Thriller", {sibling: sibling_path}, {}, name="new-sibling",
                       created_at="2026-10-27T00:00:00+00:00")
    load = _loader({SEASON: _approved(config)}, {})
    chosen = _next(config, load)
    assert chosen is not None and chosen.files == (sibling,)

    _stored_folder_run(config, "tv/Thriller", {problem: EPISODE}, {}, name="new-problem",
                       created_at="2026-10-28T00:00:00+00:00")
    chosen = _next(config, load)
    assert chosen is not None and set(chosen.files) == {problem, sibling}


def test_a_new_problem_between_selection_and_queueing_keeps_admission_waiting(tmp_path: Path) -> None:
    config = _config(tmp_path)
    item_id = _waiting_episode(config, EPISODE, 1_000)
    _stored_folder_run(config, "tv/Thriller", {item_id: EPISODE}, {item_id: ("stopped", CONTROLLER_RESTART_STOP_REASON)})

    with open_db(config.paths.db_path) as connection:
        assert background_queue_blocker(connection, config, SEASON, library_item_ids=[item_id], computers=[]) == {"ok": False, "code": KIND_QUEUE_WAITS_CODE}


def test_completed_files_waiting_for_publication_are_not_offered_again(tmp_path: Path) -> None:
    config = _config(tmp_path)
    staged = _waiting_episode(config, EPISODE, 1_000, status="validated")
    sibling_path = f"{SEASON}/e02.mkv"
    sibling = _waiting_episode(config, sibling_path, 100)
    with open_db(config.paths.db_path) as connection:
        connection.execute(staged_artifacts.insert().values(
            library_item_id=staged, manifest_run_id="finished", staging_path="finished.mkv", source_path="original.mkv",
            staging_size_bytes=100, validated_at="now", updated_at="now",
        ))

    chosen = _next(config, _loader({SEASON: _approved(config)}, {}))

    assert chosen is not None and chosen.files == (sibling,)


@pytest.mark.parametrize("scope", [SEASON, "tv/Thriller"])
def test_automatic_subset_queue_preserves_the_problem_files_custody_record(tmp_path: Path, scope: str) -> None:
    config = _config(tmp_path)
    problem = _waiting_episode(config, EPISODE, 1_000)
    sibling_path = f"{SEASON}/e02.mkv"
    sibling = _waiting_episode(config, sibling_path, 100)
    children = _stored_folder_run(config, scope, {problem: EPISODE, sibling: sibling_path},
                                  {problem: ("stopped", CONTROLLER_RESTART_STOP_REASON)})
    load = _loader({SEASON: _approved(config)}, {})
    chosen = _next(config, load)
    assert chosen is not None
    with open_db(config.paths.db_path) as connection:
        connection.execute(encode_jobs.update().where(encode_jobs.c.job_id == children[problem]).values(
            last_host_json=json.dumps({"key": "retained-computer", "mode": "ssh"}),
        ))
        before = load_encode_job(connection, children[problem])

    result, manifests = _queue(config, chosen.season, load, only_library_item_ids=chosen.files, persist_jobs=True)

    assert result["ok"], result
    assert {item["library_item_id"] for manifest in manifests for item in manifest["items"]} == {sibling}
    with open_db(config.paths.db_path) as connection:
        after = load_encode_job(connection, children[problem])
    assert before is not None and after is not None
    custody_fields = ("job_id", "status", "terminal_reason", "manifest_path", "manifest_indexes", "last_host", "worker_id", "process_pid")
    assert {field: after[field] for field in custody_fields} == {field: before[field] for field in custody_fields}


def test_a_newer_completion_does_not_reconcile_an_earlier_restart_stopped_writer(tmp_path: Path) -> None:
    config = _config(tmp_path)
    item_id = _waiting_episode(config, EPISODE, 1_000)
    children = _stored_folder_run(config, "tv/Thriller", {item_id: EPISODE},
                                  {item_id: ("stopped", CONTROLLER_RESTART_STOP_REASON)})
    _stored_folder_run(config, SEASON, {item_id: EPISODE}, {}, name="later-completion",
                       created_at="2026-10-27T00:00:00+00:00")
    load = _loader({SEASON: _approved(config)}, {})

    assert _next(config, load) is None
    assert _displayed_episode(config, item_id, EPISODE)["stage"] == "needs_you"

    with open_db(config.paths.db_path) as connection:
        connection.execute(encode_jobs.update().where(encode_jobs.c.job_id == children[item_id]).values(status="completed"))
    chosen = _next(config, load)
    assert chosen is not None and chosen.files == (item_id,)


@pytest.mark.parametrize("status,stage", [("running", "compressing"), ("queued", "waiting"), ("needs_attention", "needs_you")])
def test_retained_writer_does_not_hide_current_work_or_its_size_question(tmp_path: Path, status: str, stage: str) -> None:
    config = _config(tmp_path)
    item_id = _waiting_episode(config, EPISODE, 1_000)
    _stored_folder_run(config, "tv/Thriller", {item_id: EPISODE},
                       {item_id: ("stopped", CONTROLLER_RESTART_STOP_REASON)})
    children = _stored_folder_run(config, SEASON, {item_id: EPISODE}, {item_id: (status, None)}, name="current",
                                  created_at="2026-10-27T00:00:00+00:00")
    with open_db(config.paths.db_path) as connection:
        connection.execute(encode_jobs.update().where(encode_jobs.c.job_id == children[item_id]).values(progress_json=json.dumps({
            "progress_state": "encoding", "percent_complete": 37,
            "failure_analysis": {"kind": "quality_floor_size_conflict", "retry_strategy": "needs_operator_approval",
                "target_size_bytes": 500, "proposed_target_size_bytes": 900, "item_rel_path": EPISODE},
        })))
    episode = _displayed_episode(config, item_id, EPISODE)
    assert episode["stage"] == stage
    assert {reason["code"] for reason in episode["additional_wait_reasons"]} == {"restart_stopped"}
    if status == "running":
        assert episode["percent_complete"] == 37
    if status == "needs_attention":
        assert episode["size_question"]["job_id"] == children[item_id]


def test_unknown_held_membership_is_visible_for_every_file_it_holds(tmp_path: Path) -> None:
    config = _config(tmp_path)
    first = _waiting_episode(config, EPISODE, 1_000)
    sibling_path = f"{SEASON}/e02.mkv"
    sibling = _waiting_episode(config, sibling_path, 1_000)
    job_id = _encode_job(config, SEASON, "needs_attention")
    with open_db(config.paths.db_path) as connection:
        connection.execute(encode_jobs.update().where(encode_jobs.c.job_id == job_id).values(
            progress_json=json.dumps({"current_item_rel_path": EPISODE})))
    assert _next(config, _loader({SEASON: _approved(config)}, {})) is None
    assert [_displayed_episode(config, item, path)["stage"] for item, path in ((first, EPISODE), (sibling, sibling_path))] == [
        "needs_you", "needs_you"]


@pytest.mark.parametrize("status,failure_kind", [
    ("stopped", None), ("needs_attention", "worker_restart"), ("needs_attention", "stale_lease"),
])
def test_a_newer_completion_cannot_hide_other_retained_writer_custody(
        tmp_path: Path, status: str, failure_kind: str | None,
) -> None:
    config = _config(tmp_path)
    config.raw["media"].update({"staging_root": str(tmp_path / "staging"), "output_container": "mkv"})
    item_id = _waiting_episode(config, EPISODE, 1_000)
    children = _stored_folder_run(config, "tv/Thriller", {item_id: EPISODE}, {item_id: (status, None)})
    _stored_folder_run(config, SEASON, {item_id: EPISODE}, {}, name="later-completion",
                       created_at="2026-10-27T00:00:00+00:00")
    with open_db(config.paths.db_path) as connection:
        connection.execute(encode_jobs.update().where(encode_jobs.c.job_id == children[item_id]).values(
            last_failure_kind=failure_kind, host_json=json.dumps({"host": "writer.example", "mode": "ssh"}),
            attempt_count=1, started_at="2026-10-26T00:00:00+00:00",
        ))
    load = _loader({SEASON: _approved(config)}, {})

    assert _next(config, load) is None

    from mediaforce.web.runtime.encode_runtime import _remote_cleanup_receipt

    with open_db(config.paths.db_path) as connection:
        job = load_encode_job(connection, children[item_id])
        assert job is not None
        items = json.loads(Path(job["manifest_path"]).read_text(encoding="utf-8"))["items"]
        receipt = _remote_cleanup_receipt(config, job, items)
        connection.execute(encode_jobs.update().where(encode_jobs.c.job_id == children[item_id]).values(
            progress_json=json.dumps({"remote_cleanup_verified": receipt}),
        ))
    assert _next(config, load) is not None
    with open_db(config.paths.db_path) as connection:
        connection.execute(encode_jobs.update().where(encode_jobs.c.job_id == children[item_id]).values(attempt_count=2))
    assert _next(config, load) is None


def test_a_catalog_path_change_does_not_hide_a_stopped_writer_for_the_same_item(tmp_path: Path) -> None:
    config = _config(tmp_path)
    item_id = _waiting_episode(config, EPISODE, 1_000)
    _stored_folder_run(config, "tv/Thriller", {item_id: EPISODE}, {item_id: ("stopped", CONTROLLER_RESTART_STOP_REASON)})
    renamed = f"{OTHER_SEASON}/renamed.mkv"
    with open_db(config.paths.db_path) as connection:
        connection.execute(library_items.update().where(library_items.c.id == item_id).values(rel_path=renamed, parent_dir=OTHER_SEASON))

    assert _next(config, _loader({OTHER_SEASON: _approved(config)}, {})) is None
    assert _displayed_episode(config, item_id, renamed)["stage"] == "needs_you"


@pytest.mark.parametrize("indexes", [None, [], [99], [0, 99], "0"])
def test_unknown_shard_membership_cannot_clear_an_older_question(tmp_path: Path, indexes: Any) -> None:
    config = _config(tmp_path)
    item_id = _waiting_episode(config, EPISODE, 1_000)
    _stored_folder_run(config, "tv/Thriller", {item_id: EPISODE}, {item_id: ("needs_attention", None)})
    children = _stored_folder_run(config, SEASON, {item_id: EPISODE}, {}, name="new",
                                  created_at="2026-10-27T00:00:00+00:00")
    with open_db(config.paths.db_path) as connection:
        connection.execute(encode_jobs.update().where(encode_jobs.c.job_id == children[item_id]).values(
            manifest_indexes_json=json.dumps(indexes) if indexes is not None else None,
        ))
        child = load_encode_job(connection, children[item_id])
    assert child is not None
    assert encode_run_manifest_files(child, strict_indexes=True) == []
    assert encode_run_manifest_rel_paths(child)
    assert _next(config, _loader({SEASON: _approved(config)}, {})) is None
    assert _displayed_episode(config, item_id, EPISODE)["stage"] == "needs_you"


def test_an_undone_keep_original_is_not_held_by_its_old_backstop_stop(tmp_path: Path) -> None:
    config = _config(tmp_path)
    item_id = _waiting_episode(config, EPISODE, 1_000)
    children = _stored_folder_run(config, SEASON, {item_id: EPISODE}, {item_id: ("stopped", KEPT_ORIGINAL_TERMINAL_REASON)})
    with open_db(config.paths.db_path) as connection:
        connection.execute(motion_keep_decisions.insert().values(
            library_item_id=item_id, source_fingerprint=EPISODE, reason_code="mixed_motion", prefix=SEASON, kept_at="now",
        ))
        child = load_encode_job(connection, children[item_id])
    load = _loader({SEASON: _approved(config)}, {})
    assert _next(config, load) is None
    assert child is not None and not unfinished_child_reason(child)[2]

    with open_db(config.paths.db_path) as connection:
        connection.execute(motion_keep_decisions.delete().where(motion_keep_decisions.c.library_item_id == item_id))
    chosen = _next(config, load)
    assert chosen is not None and chosen.files == (item_id,)


def test_a_declined_size_exception_is_not_automatically_asked_again(tmp_path: Path) -> None:
    config = _config(tmp_path)
    item_id = _waiting_episode(config, EPISODE, 1_000)
    children = _stored_folder_run(config, SEASON, {item_id: EPISODE}, {item_id: ("needs_attention", None)})
    with open_db(config.paths.db_path) as connection:
        connection.execute(encode_jobs.update().where(encode_jobs.c.job_id == children[item_id]).values(
            progress_json=json.dumps({"failure_analysis": {"owner_size_decision": {"answer": "keep_original"}}}),
        ))

    assert _next(config, _loader({SEASON: _approved(config)}, {})) is None


@pytest.mark.parametrize("identity", [None, True, False, 0, -1, "not-an-item-id"])
def test_legacy_or_malformed_item_identity_uses_its_recorded_path(tmp_path: Path, identity: Any) -> None:
    config = _config(tmp_path)
    _waiting_episode(config, f"{OTHER_SEASON}/unrelated.mkv", 100)
    item_id = _waiting_episode(config, EPISODE, 1_000)
    _stored_folder_run(config, SEASON, {item_id: EPISODE}, {item_id: ("stopped", CONTROLLER_RESTART_STOP_REASON)})
    manifest = config.paths.run_manifest_dir / "old.json"
    manifest.write_text(json.dumps({"items": [{"library_item_id": identity, "rel_path": EPISODE}]}))

    assert _next(config, _loader({SEASON: _approved(config)}, {})) is None


def _approve_stale_kind(config: MediaforceConfig, kind: str) -> None:
    approve_kind(config, kind, APPROVED_SEASON, _approved(config, size_mb=150 if kind == "cartoon" else 300), approved_at="now")
    path = config.paths.web_state_dir / "kinds" / f"{kind}.json"
    saved_kind = json.loads(path.read_text())
    saved_kind["accepted_policy_hash"] = "a different policy"
    path.write_text(json.dumps(saved_kind))


@pytest.mark.parametrize("stale_kind", [False, True])
@pytest.mark.parametrize("kind", [LIVE_ACTION, "unmeasured", "cartoon"])
def test_old_samples_follow_a_reusable_kind_while_its_newest_sample_stays_visible(
        tmp_path: Path, kind: str, stale_kind: bool,
) -> None:
    config = _config(tmp_path)
    if stale_kind and kind in APPROVABLE_KINDS:
        _approve_stale_kind(config, kind)
    folders = {season: _review_ready(sample_item=_approved_on(config, f"{season}/e00.mkv", size_mb=150 if kind == "cartoon" else 300)["sample_item"])
               for season in [SEASON, OTHER_SEASON]}
    load = _loader(folders, {SEASON: kind, OTHER_SEASON: kind})
    sources = PageStateSources(load, lambda *_args: {})
    with open_db(config.paths.db_path) as connection:
        for index, season in enumerate([SEASON, OTHER_SEASON]):
            connection.execute(calibration_jobs.insert().values(
                job_id=f"sample-{index}", prefix=season, status="pending_review", lane="sample", action="sample",
                host_json="{}", policy_json="{}", sample_item_json="{}",
                created_at=f"2026-10-29T0{index}:00:00+00:00", updated_at="now",
                finished_at=f"2026-10-29T0{index}:30:00+00:00"))
        connection.commit()
        for season in folders:
            _content_item(connection, f"{season}/e01.mkv", status="discovered", codec="h264", current_dark=0.0)
        connection.commit()
        report = {"seasons": [{"season": season, "kind": kind, "reason": "no_measured_original" if kind == "unmeasured" else None} for season in folders],
                  "kinds_by_season": {season: kind for season in folders}}
        with patch("mediaforce.web.runtime.kind_approvals.season_kind_report", return_value=report):
            states = card_page_states(connection, config, [(season, None, None) for season in folders], sources)
        reusable = kind in APPROVABLE_KINDS and not stale_kind
        assert states[SEASON]["key"] == ("waiting_for_measurement" if kind == "unmeasured" else
                                         "waiting_for_kind" if reusable else "ready_to_compare")
        assert states[SEASON]["needs_you"] == (not reusable and kind != "unmeasured")
        assert states[OTHER_SEASON]["key"] == ("waiting_for_measurement" if kind == "unmeasured" else "ready_to_compare")
        assert states[OTHER_SEASON]["needs_you"] == (kind != "unmeasured")
        assert load(config, SEASON) == folders[SEASON]


def test_kind_approval_replaces_old_sample_decision_and_allows_queueing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _finished_sample(config, SEASON)
    saved = _review_ready()
    load = _loader({SEASON: saved}, {SEASON: LIVE_ACTION})
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="2026-10-29T00:00:00+00:00")
    with open_db(config.paths.db_path) as connection:
        with patch("mediaforce.web.runtime.kind_approvals.season_kind_report",
                   return_value={"seasons": [{"season": SEASON, "kind": LIVE_ACTION}]}):
            states = card_page_states(connection, config, [(SEASON, None, None)], PageStateSources(load, lambda *_args: {}))
    assert states[SEASON]["key"] == "ready_to_make"
    assert not states[SEASON]["needs_you"]
    assert states[SEASON]["approval_kind"] == LIVE_ACTION
    result, manifests = _queue(config, SEASON, load)
    assert result["ok"] and manifests
    assert load(config, SEASON) == saved


@pytest.mark.parametrize("status", ["running", "queued", "pending_review"])
def test_an_approved_kind_keeps_active_samples_and_review_blocked_decisions(tmp_path: Path, status: str) -> None:
    config = _config(tmp_path)
    load = _loader({SEASON: _review_ready()}, {SEASON: LIVE_ACTION})
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="2026-10-29T00:00:00+00:00")
    with open_db(config.paths.db_path) as connection:
        connection.execute(calibration_jobs.insert().values(
            job_id="sample", prefix=SEASON, status=status, lane="sample", action="sample",
            host_json="{}", policy_json="{}", sample_item_json="{}", created_at="2026-10-28T00:00:00+00:00", updated_at="2026-10-28T00:30:00+00:00",
            finished_at="2026-10-28T00:30:00+00:00" if status == "pending_review" else None))
        connection.commit()
        with patch("mediaforce.web.runtime.kind_approvals.season_kind_report",
                   return_value={"seasons": [{"season": SEASON, "kind": LIVE_ACTION}]}), \
                patch("mediaforce.web.runtime.page_state.quality_risk_blocks_production", return_value=status == "pending_review"):
            states = card_page_states(connection, config, [(SEASON, None, None)], PageStateSources(load, lambda *_args: {}))
    assert states[SEASON]["key"] == {"running": "making_test", "queued": "sample_waiting",
                                     "pending_review": "ready_to_compare"}[status]
    assert states[SEASON]["needs_you"] == (status == "pending_review")


@pytest.mark.parametrize("sample_status", ["pending_review", "completed"])
@pytest.mark.parametrize("stale_kind", [False, True])
def test_kind_page_keeps_the_newest_sample_even_when_its_season_has_finished(
        tmp_path: Path, stale_kind: bool, sample_status: str,
) -> None:
    config = _config(tmp_path)
    if stale_kind:
        _approve_stale_kind(config, LIVE_ACTION)
    done = "tv/Done/Season 1"
    folders = {season: _review_ready(sample_item=_approved_on(config, f"{season}/e00.mkv")["sample_item"])
               for season in [SEASON, OTHER_SEASON, done]}
    load = _loader(folders, {season: LIVE_ACTION for season in folders})
    with open_db(config.paths.db_path) as connection:
        for index, season in enumerate(folders):
            published = _content_item(connection, f"{season}/e00.mkv", status="promoted", codec="av1", current_dark=0.0)
            _admit_historical_original(connection, published, dark=0.5)
            if season != done:
                _content_item(connection, f"{season}/e01.mkv", status="discovered", codec="h264", current_dark=0.0)
            connection.execute(series_metadata.insert().values(
                series_prefix="/".join(season.split("/")[:2]), tmdb_genres_json='["Drama"]', updated_at="now"))
            connection.execute(calibration_jobs.insert().values(
                job_id=f"sample-{index}", prefix=season, status=sample_status, lane="sample", action="sample",
                host_json="{}", policy_json="{}", sample_item_json="{}",
                created_at=f"2026-10-29T0{index}:00:00+00:00", updated_at="now",
                finished_at=f"2026-10-29T0{index}:30:00+00:00"))
        connection.commit()
        kind = next(row for row in kinds_payload(connection, config, load_calibration_state=load)["kinds"]
                    if row["kind"] == LIVE_ACTION)
        states = card_page_states(connection, config, [(season, None, None) for season in folders],
                                  PageStateSources(load, lambda *_args: {}))
        if not stale_kind:
            folders[OTHER_SEASON] = _approved_on(config, f"{OTHER_SEASON}/e00.mkv")
            folders[OTHER_SEASON]["accepted_at"] = "2026-10-29T03:00:00+00:00"
            decided = next(row for row in kinds_payload(connection, config, load_calibration_state=load)["kinds"]
                           if row["kind"] == LIVE_ACTION)
            after = card_page_states(connection, config, [(SEASON, None, None)], PageStateSources(load, lambda *_args: {}))[SEASON]
            assert decided["settings"]
            assert after["key"] == "waiting_for_kind" and not after["needs_you"]
    assert (kind["approval"] is not None) == stale_kind
    assert kind["sample_season"] == done
    assert states[done]["key"] == "ready_to_compare"
    assert states[SEASON]["key"] == ("ready_to_compare" if stale_kind else "waiting_for_kind")


@pytest.mark.parametrize("finished_at", ["2026-10-29T01:00:00+00:00", "unknown", ""])
@pytest.mark.parametrize("scope", [SEASON, "tv/Thriller"])
def test_newer_or_unknown_samples_and_show_samples_keep_their_decision(
        tmp_path: Path, finished_at: str, scope: str,
) -> None:
    config = _config(tmp_path)
    _waiting_episode(config, EPISODE, 1_000)
    _finished_sample(config, scope, finished_at)
    saved = _review_ready()
    load = _loader({scope: saved}, {SEASON: LIVE_ACTION})
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="2026-10-29T00:00:00+00:00")
    assert effective_production_approval(config, EPISODE, load) is None
    assert production_calibration(config, SEASON, load) == (scope, saved)
    assert _next(config, load) is None
    with open_db(config.paths.db_path) as connection, patch(
        "mediaforce.web.runtime.kind_approvals.season_kind_report",
        return_value={"seasons": [{"season": SEASON, "kind": LIVE_ACTION}]},
    ):
        state = card_page_states(connection, config, [(scope, None, None)], PageStateSources(load, lambda *_args: {}))[scope]
    assert state["key"] == "ready_to_compare" and state["needs_you"]


def test_never_sampled_seasons_stay_available_while_other_samples_run(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _finished_sample(config, SEASON)
    with open_db(config.paths.db_path) as connection:
        connection.execute(calibration_jobs.update().values(status="running", finished_at=None))
        connection.commit()
        sources = PageStateSources(_loader({SEASON: _review_ready()}, {SEASON: LIVE_ACTION, OTHER_SEASON: LIVE_ACTION}), lambda *_args: {})
        states = card_page_states(connection, config, [(SEASON, None, None), (OTHER_SEASON, None, None)], sources)
    assert states[SEASON]["key"] == "making_test"
    assert states[OTHER_SEASON]["key"] == "needs_test"
    assert states[OTHER_SEASON]["primary_action"] == "make_sample"


@pytest.mark.parametrize("parent", ["tv/Thriller", "tv"])
def test_undecided_kind_preserves_an_older_sample_with_a_saved_parent_sample(tmp_path: Path, parent: str) -> None:
    config = _config(tmp_path)
    _finished_sample(config, SEASON)
    _finished_sample(config, OTHER_SEASON, "2026-10-29T01:00:00+00:00")
    load = _loader({SEASON: _review_ready(), OTHER_SEASON: _review_ready(), parent: _review_ready()},
                   {SEASON: LIVE_ACTION, OTHER_SEASON: LIVE_ACTION})
    with open_db(config.paths.db_path) as connection:
        report = {"seasons": [{"season": season, "kind": LIVE_ACTION} for season in [SEASON, OTHER_SEASON]]}
        with patch("mediaforce.web.runtime.kind_approvals.season_kind_report", return_value=report):
            state = card_page_states(connection, config, [(SEASON, None, None)], PageStateSources(load, lambda *_args: {}))[SEASON]
    assert state["key"] == "ready_to_compare" and state["needs_you"]


@pytest.mark.parametrize("measured_kind", [LIVE_ACTION, "cartoon"])
def test_measurement_releases_old_samples_to_the_kind_or_its_own_decision(tmp_path: Path, measured_kind: str) -> None:

    config = _config(tmp_path)
    saved = _review_ready()
    kinds = {SEASON: "unmeasured"}
    load = _loader({SEASON: saved}, kinds)
    _finished_sample(config, SEASON)
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="2026-10-29T00:00:00+00:00")
    sources = PageStateSources(load, lambda *_args: {})
    def report(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        kind = kinds[SEASON]
        return {"seasons": [{"season": SEASON, "kind": kind,
                              "reason": "no_measured_original" if kind == "unmeasured" else None}]}

    with open_db(config.paths.db_path) as connection, patch(
        "mediaforce.web.runtime.kind_approvals.season_kind_report", side_effect=report,
    ):
        waiting = card_page_states(connection, config, [(SEASON, None, None)], sources)[SEASON]
        assert waiting["key"] == "waiting_for_measurement"
        assert not waiting["needs_you"] and waiting["primary_action"] is None
        window = app_window_payload(connection, season_cards=[{"prefix": SEASON, "page_state": waiting}],
                                    computers=[], controller_storage={}, storage_admits_work=False,
                                    library_types=config.library_type_map, observed_at=datetime.now(UTC))
        assert not window["samples"]["waiting_on_you"]
        assert not window["work"]["seasons_needing_you"]
        kinds[SEASON] = measured_kind
        measured = card_page_states(connection, config, [(SEASON, None, None)], sources)[SEASON]
    assert measured["key"] == ("ready_to_make" if measured_kind == LIVE_ACTION else "ready_to_compare")
    assert measured["needs_you"] == (measured_kind != LIVE_ACTION)
    assert load(config, SEASON) == saved


@pytest.mark.parametrize("status", ["running", "queued", "failed", "pending_review"])
def test_unmeasured_seasons_keep_running_samples_and_wait_after_they_finish(tmp_path: Path, status: str) -> None:
    config = _config(tmp_path)
    _finished_sample(config, SEASON)
    _waiting_episode(config, EPISODE, 1_000)
    load = _loader({SEASON: _review_ready()}, {SEASON: "unmeasured"})
    with open_db(config.paths.db_path) as connection:
        connection.execute(calibration_jobs.update().values(status=status))
        connection.commit()
        state = card_page_states(connection, config, [(SEASON, None, None)], PageStateSources(load, lambda *_args: {}))[SEASON]
    expected = {"running": "making_test", "queued": "sample_waiting"}.get(status, "waiting_for_measurement")
    assert state["key"] == expected
    assert not state["needs_you"]


@pytest.mark.parametrize("measured", [False, True])
@pytest.mark.parametrize("saved_sample", [False, True])
def test_missing_genres_only_waits_for_measurement_when_original_measurements_are_missing(
        tmp_path: Path, measured: bool, saved_sample: bool,
) -> None:
    config = _config(tmp_path)
    with open_db(config.paths.db_path) as connection:
        item_id = _content_item(connection, EPISODE, status="discovered", codec="h264", current_dark=0.5)
        connection.commit()
    kinds = SeasonKinds()
    load = KindAwareLoader(lambda _config, prefix: _review_ready() if saved_sample and prefix == SEASON else None, kinds)
    sources = PageStateSources(load, lambda *_args: {})
    with open_db(config.paths.db_path) as connection:
        before = card_page_states(connection, config, [(SEASON, None, None)], sources)[SEASON]
        assert before["key"] == "waiting_for_measurement" and not before["needs_you"]
        if measured:
            _admit_historical_original(connection, item_id, dark=0.5)
            connection.commit()
        state = card_page_states(connection, config, [(SEASON, None, None)], sources)[SEASON]
    assert kinds(config, SEASON) == "unmeasured"
    assert state["key"] == (("ready_to_compare" if saved_sample else "needs_test") if measured else "waiting_for_measurement")
    assert state["needs_you"] == (measured and saved_sample)


@pytest.mark.parametrize("failed_fingerprint", [None, "stale", "current"])
def test_blocked_measuring_names_source_conflicts_and_current_failures_without_sample_approval(
        tmp_path: Path, failed_fingerprint: str | None,
) -> None:
    config = _config(tmp_path)
    with open_db(config.paths.db_path) as connection:
        item_id = _content_item(connection, EPISODE, status="discovered", codec="h264", current_dark=0.5)
        _admit_historical_original(connection, item_id, dark=0.5)
        first = connection.execute(select(source_measurements)).mappings().one()
        append_measurement(connection, version_id=first["version_id"], kind=first["kind"],
                           binding=first["binding"], summary=_fingerprint(0.0),
                           provenance=json.loads(first["provenance_json"]), measured_at=None, recorded_at="now")
        if failed_fingerprint:
            fingerprint = connection.execute(select(library_items.c.content_version_fingerprint)
                                             .where(library_items.c.id == item_id)).scalar_one()
            connection.execute(library_item_evidence_state.insert().values(
                library_item_id=item_id, evidence_kind="media_fingerprint", state="missing", policy_hash="fixture",
                work_status="failed", work_source_fingerprint=fingerprint if failed_fingerprint == "current" else "old",
                last_error="storage_io", updated_at="now"))
        connection.commit()
        report = kinds_payload(connection, config, load_calibration_state=lambda *_args: None)
        assert report["unmeasured_seasons"] == 1
        load = KindAwareLoader(lambda *_args: _review_ready(), SeasonKinds())
        state = card_page_states(connection, config, [(SEASON, None, None)], PageStateSources(load, lambda *_args: {}))[SEASON]
    assert state["key"] == "waiting_for_measurement" and not state["needs_you"]
    assert state["primary_action"] is None
    assert state["wait_detail"]
    waits = load.sample_waits(config)[SEASON]
    assert waits.measurement_reasons == (("conflicting_measurements", "original_unavailable", "storage_io") if failed_fingerprint == "current"
                                         else ("conflicting_measurements", "original_unavailable"))


def test_kind_sample_approval_covers_other_shows_and_keeps_watched_evidence(tmp_path: Path) -> None:
    config = _config(tmp_path)
    calibration = _approved_on(config, f"{APPROVED_SEASON}/e01.mkv")
    calibration["browser_review_ready"] = True
    calibration["review_pairs"] = [{
        "source_clip": {"path": "/review-media/watched/source.mp4", "timestamp_seconds": 600.0, "size_bytes": 1000},
        "preview_clip": {"path": "/review-media/watched/preview.mp4", "size_bytes": 100},
    }]
    watched_source = config.paths.review_dir / "watched" / "source.mp4"
    watched_sample = config.paths.review_dir / "watched" / "preview.mp4"
    watched_source.parent.mkdir(parents=True)
    watched_source.write_bytes(b"original clip")
    watched_sample.write_bytes(b"sample clip")
    watched_moments = sample_moments(calibration)
    folders = {APPROVED_SEASON: {key: value for key, value in calibration.items() if not key.startswith("accepted_")}}
    kinds = {APPROVED_SEASON: LIVE_ACTION, SEASON: LIVE_ACTION, OTHER_SEASON: LIVE_ACTION}
    load = _loader(folders, kinds)
    _finished_sample(config, APPROVED_SEASON)
    with open_db(config.paths.db_path) as connection:
        for season in kinds:
            published = _content_item(connection, f"{season}/e00.mkv", status="promoted", codec="av1", current_dark=0.0)
            _admit_historical_original(connection, published, dark=0.5)
            _content_item(connection, f"{season}/e01.mkv", status="discovered", codec="h264", current_dark=0.0)
            connection.execute(series_metadata.insert().values(
                series_prefix="/".join(season.split("/")[:2]), tmdb_genres_json='["Drama"]', updated_at="now"))
        before = kinds_payload(connection, config, load_calibration_state=load)
    assert sample_approval_kind(config, before, APPROVED_SEASON, calibration, kind_of=lambda _config, source: kinds.get(source)) == LIVE_ACTION

    def save(*_args: Any) -> dict[str, Any]:
        folders[APPROVED_SEASON] = {**calibration, "accepted_draft_hash": "draft-1"}
        return {"ok": True}

    result = approve_sample(
        APPROVED_SEASON, set(), "draft-1", scope=LIVE_ACTION,
        representative_kind=sample_approval_kind(config, before, APPROVED_SEASON, calibration, kind_of=lambda _config, source: kinds.get(source)), save_profile=save,
        queue_encode=lambda *_args: {"ok": True},
        approve_kind=lambda kind, prefix, draft: approve_kind_action(
            config, kind, prefix, load_calibration_state=load, kind_of=lambda _config, source_season: kinds.get(source_season),
            approved_at="2026-10-30T01:44:00+00:00", reviewed_draft_hash=draft,
        ),
    )
    assert result["ok"]
    approval = effective_production_approval(config, SEASON, load)
    assert approval is not None and approval.kind == LIVE_ACTION and approval.current
    _finished_sample(config, OTHER_SEASON, "2026-10-30T02:00:00+00:00")
    folders[APPROVED_SEASON] = {**calibration, "job_id": "replacement-sample", "review_pairs": []}
    with open_db(config.paths.db_path) as connection:
        after = kinds_payload(connection, config, load_calibration_state=load)
    darker = next(kind for kind in after["kinds"] if kind["kind"] == LIVE_ACTION)
    assert darker["sample_season"] == APPROVED_SEASON
    assert darker["approval"]["from_prefix"] == APPROVED_SEASON
    assert darker["approval"]["sample_moments"] == watched_moments
    assert sample_approval_kind(config, after, APPROVED_SEASON, folders[APPROVED_SEASON],
                                kind_of=lambda _config, source: kinds.get(source)) is None
    watched_source.unlink()
    with open_db(config.paths.db_path) as connection:
        missing = kinds_payload(connection, config, load_calibration_state=load)
    assert next(kind for kind in missing["kinds"] if kind["kind"] == LIVE_ACTION)["approval"]["sample_moments"] == []


@pytest.mark.parametrize("size_mode,source_kind,job_id,eligible", [
    ("normalized", LIVE_ACTION, "sample-job", True), ("absolute", LIVE_ACTION, "sample-job", False),
    ("normalized", "cartoon", "sample-job", False), ("normalized", LIVE_ACTION, "", False),
])
def test_only_a_scalable_sample_of_the_kind_offers_kind_approval(
        tmp_path: Path, size_mode: str, source_kind: str, job_id: str, eligible: bool,
) -> None:
    config = _config(tmp_path)
    calibration = _approved(config, size_mode=size_mode, job_id=job_id)
    calibration["sample_item"]["rel_path"] = f"{APPROVED_SEASON}/e01.mkv"
    for key in list(calibration):
        if key.startswith("accepted_"):
            calibration.pop(key)
    facts = {"kinds": [{"kind": LIVE_ACTION, "sample_season": APPROVED_SEASON}]}
    result = sample_approval_kind(config, facts, APPROVED_SEASON, calibration, kind_of=lambda *_args: source_kind)
    assert (result == LIVE_ACTION) == eligible
    assert not any(key.startswith("accepted_") for key in calibration)



def test_kind_extension_never_copies_a_different_approved_draft(tmp_path: Path) -> None:
    config = _config(tmp_path)
    calibration = {**_approved_on(config, f"{APPROVED_SEASON}/e01.mkv"), "accepted_draft_hash": "replacement-draft"}
    result = approve_kind_action(
        config, LIVE_ACTION, APPROVED_SEASON, load_calibration_state=_loader({APPROVED_SEASON: calibration}, {}),
        kind_of=lambda *_args: LIVE_ACTION, approved_at="now", reviewed_draft_hash="watched-draft",
    )
    assert result == {"ok": False, "code": "sample_changed"}
    assert load_kind_approval(config, LIVE_ACTION) is None

def _completed_and_waiting_seasons(connection: DBClient) -> None:
    for season in [APPROVED_SEASON, SEASON]:
        published = _content_item(connection, f"{season}/e00.mkv", status="promoted", codec="av1", current_dark=0.0)
        _admit_historical_original(connection, published, dark=0.5)
        connection.execute(series_metadata.insert().values(
            series_prefix="/".join(season.split("/")[:2]), tmdb_genres_json='["Drama"]', updated_at="now"))
    _content_item(connection, f"{SEASON}/e01.mkv", status="discovered", codec="h264", current_dark=0.0)


@pytest.mark.parametrize("sample_status", ["pending_review", "completed", "running", "failed"])
@pytest.mark.parametrize("kind_approved", [False, True])
def test_finished_seasons_newer_sample_stays_with_its_kind_and_reaches_attention(
        tmp_path: Path, sample_status: str, kind_approved: bool,
) -> None:
    config = _config(tmp_path)
    folders = {APPROVED_SEASON: _review_ready(**_approved_on(config, f"{APPROVED_SEASON}/e00.mkv")), SEASON: _review_ready()}
    load = _loader(folders, {APPROVED_SEASON: LIVE_ACTION, SEASON: LIVE_ACTION})
    _finished_sample(config, SEASON, "2026-10-28T00:00:00+00:00")
    _finished_sample(config, APPROVED_SEASON, "2026-10-29T00:00:00+00:00")
    if kind_approved:
        assert approve_kind(config, LIVE_ACTION, APPROVED_SEASON, folders[APPROVED_SEASON], approved_at="now")["ok"]
    with open_db(config.paths.db_path) as connection:
        _completed_and_waiting_seasons(connection)
        connection.execute(calibration_jobs.update().where(calibration_jobs.c.prefix == APPROVED_SEASON).values(status=sample_status))
        connection.commit()
        kinds = kinds_payload(connection, config, load_calibration_state=load)["kinds"]
    darker = next(kind for kind in kinds if kind["kind"] == LIVE_ACTION)
    assert darker["sample_season"] == (SEASON if sample_status == "failed" and not kind_approved else APPROVED_SEASON)
    assert darker["needs_you"] == (not kind_approved)
    assert darker["sample_ready"] == (not kind_approved and sample_status in {"pending_review", "completed"})
    if not kind_approved and sample_status == "failed":
        folders[APPROVED_SEASON]["accepted_at"] = "2026-10-30T00:00:00+00:00"
        with open_db(config.paths.db_path) as connection:
            settled = next(row for row in kinds_payload(connection, config, load_calibration_state=load)["kinds"] if row["kind"] == LIVE_ACTION)
        assert settled["sample_season"] == SEASON
    if not kind_approved and sample_status == "completed":
        folders[APPROVED_SEASON]["review_pairs"] = []
        with open_db(config.paths.db_path) as connection:
            purged = next(row for row in kinds_payload(connection, config, load_calibration_state=load)["kinds"] if row["kind"] == LIVE_ACTION)
        assert purged["sample_status"] == "choose_another_show"
        assert not purged["sample_ready"] and purged["settings"]



@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("status", ["pending_review", "completed"])
@pytest.mark.parametrize("suitable_older", [False, True])
def test_a_sample_that_cannot_cover_a_kind_stays_visible_without_starting_a_sample_for_every_show(
        tmp_path: Path, missing: bool, status: str, suitable_older: bool,
) -> None:
    config = _config(tmp_path)
    folders = {SEASON: _review_ready(sample_item=_approved_on(config, EPISODE)["sample_item"]) if suitable_older else _review_ready()}
    if not missing:
        folders[APPROVED_SEASON] = _approved(config, size_mode="absolute")
        folders[APPROVED_SEASON]["sample_item"]["rel_path"] = f"{APPROVED_SEASON}/e00.mkv"
    load = _loader(folders, {APPROVED_SEASON: LIVE_ACTION, SEASON: LIVE_ACTION})
    _finished_sample(config, SEASON, "2026-10-28T00:00:00+00:00")
    _finished_sample(config, APPROVED_SEASON, "2026-10-29T00:00:00+00:00")
    with open_db(config.paths.db_path) as connection:
        _completed_and_waiting_seasons(connection)
        connection.execute(calibration_jobs.update().where(calibration_jobs.c.prefix == APPROVED_SEASON).values(status=status))
        connection.commit()
        darker = next(kind for kind in kinds_payload(connection, config, load_calibration_state=load)["kinds"] if kind["kind"] == LIVE_ACTION)
    assert darker["sample_season"] == (SEASON if suitable_older else APPROVED_SEASON)
    assert not kind_sample_candidates([darker], [{"prefix": SEASON, "page_state": {"key": "needs_test"}}])
    assert darker["needs_you"] and darker["sample_ready"] == suitable_older
    assert SEASON not in load.sample_waits(config)


def test_main_window_reuses_kind_measurements_and_the_next_read_sees_new_work(tmp_path: Path) -> None:
    config = _config(tmp_path)
    load = _loader({}, {})
    with open_db(config.paths.db_path) as connection:
        with kind_snapshot(connection, config, load), patch(
                "mediaforce.web.runtime.kind_approvals.season_kind_report", side_effect=AssertionError("measured twice")):
            load.sample_waits(config)
            assert not kinds_payload(connection, config, load_calibration_state=load)["left_out"]
        _content_item(connection, EPISODE, status="discovered", codec="h264", current_dark=0.0)
        connection.commit()
        assert kinds_payload(connection, config, load_calibration_state=load)["left_out"][0]["season"] == SEASON


def test_library_reads_reuse_the_main_windows_calculations_and_the_next_read_sees_new_work(tmp_path: Path) -> None:
    from mediaforce.web import app as web_app

    config = _config(tmp_path)
    config.raw["media"]["staging_root"] = str(tmp_path / "staging")
    config.raw["media"]["output_container"] = "mkv"
    config.raw["media"]["libraries"].append({"key": "movies", "path": str(tmp_path / "movies"), "type": "movie",
                                              "availability": "production"})
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="now")
    with open_db(config.paths.db_path) as connection:
        _content_item(connection, "movies/Concert/feature.mkv", status="discovered", codec="h264", current_dark=0)
        _completed_and_waiting_seasons(connection)
    with patch("mediaforce.web.app.load_config", return_value=config):
        app = web_app.create_app(config.paths.config_path)

    async def read(topic: str) -> dict[str, Any]:
        with patch.object(web_app, "load_config", return_value=config):
            response = await app.state.summary_read.response(name=topic)
        assert response.status_code == 200
        return json.loads(response.body)["facts"]

    def seasons(shows: dict[str, Any]) -> set[str]:
        return {season["prefix"] for show in shows["shows"] for season in show["seasons"]}

    async def check() -> None:
        try:
            await read("summary")
            with (patch("mediaforce.library.candidate_selection._prepare_candidates", side_effect=AssertionError("planned again")),
                  patch("mediaforce.library.content_kinds.load_source_evidence_context", side_effect=AssertionError("measured again"))):
                await read("summary")
                assert seasons(await read("library-tv")) == {APPROVED_SEASON, SEASON}
                await read("kinds")
            _waiting_episode(config, f"{OTHER_SEASON}/Sitcom.S01E01.mkv", 1_000)
            assert seasons(await read("library-tv")) == {APPROVED_SEASON, SEASON, OTHER_SEASON}
        finally:
            await app.state.summary_read.finish()

    asyncio.run(check())


def test_activity_names_next_approved_season_while_production_waits_for_current_work(tmp_path: Path) -> None:
    from mediaforce.web.runtime.kind_approvals import next_approved_season

    config = _config(tmp_path)
    _waiting_episode(config, EPISODE, 1_000)
    _waiting_episode(config, f"{OTHER_SEASON}/e01.mkv", 2_000)
    approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="now")
    load = _loader({}, {SEASON: LIVE_ACTION, OTHER_SEASON: LIVE_ACTION})
    _encode_job(config, OTHER_SEASON, "running")
    with open_db(config.paths.db_path) as connection:
        assert next_kind_season(connection, config, load_calibration_state=load, now=0, computers=[]) is None
        following = next_approved_season(connection, config, load_calibration_state=load, now=0)
        assert following is not None and following.season == SEASON
        assert connection.execute(select(encode_jobs.c.status)).scalar_one() == "running"


@pytest.mark.parametrize("sample_status", [None, "running", "pending_review", "failed"])
def test_unapproved_kind_is_visible_before_and_after_its_sample(tmp_path: Path, sample_status: str | None) -> None:
    config = _config(tmp_path)
    folders = {SEASON: _review_ready(**_approved_on(config, f"{SEASON}/e00.mkv"))}
    for key in list(folders[SEASON]):
        if key.startswith("accepted_"):
            folders[SEASON].pop(key)
    load = _loader(folders, {SEASON: LIVE_ACTION})
    if sample_status:
        _finished_sample(config, SEASON)
    with open_db(config.paths.db_path) as connection:
        _completed_and_waiting_seasons(connection)
        if sample_status:
            connection.execute(calibration_jobs.update().values(status=sample_status))
        connection.commit()
        kinds = kinds_payload(connection, config, load_calibration_state=load)["kinds"]
    darker = next(kind for kind in kinds if kind["kind"] == LIVE_ACTION)
    assert darker["needs_you"] == (sample_status != "failed")
    assert darker["sample_status"] == ("not_started" if sample_status in {None, "failed"} else sample_status)
    assert not next(kind for kind in kinds if kind["kind"] == "cartoon")["needs_you"]


@pytest.mark.parametrize("codec,enabled,reason", [("wmv2", True, "original_format_unidentified"),
                                                 ("av1", True, None),
                                                 (None, True, None),
                                                 ("h264", False, "measurement_library_disabled")])
def test_measuring_outside_the_pipeline_names_the_reason_and_next_action(
        tmp_path: Path, codec: str | None, enabled: bool, reason: str | None,
) -> None:
    config = _config(tmp_path)
    if not enabled:
        config.raw["media"]["libraries"][0]["availability"] = "browse_only"
    with open_db(config.paths.db_path) as connection:
        item_id = _content_item(connection, EPISODE, status="discovered", codec=codec or "hevc", current_dark=0.5)
        if codec is None:
            connection.execute(library_items.update().where(library_items.c.id == item_id).values(video_codec=None))
        if codec == "av1":
            _content_item(connection, f"{SEASON}/e02.mkv", status="discovered", codec="hevc", current_dark=0.5)
        connection.commit()
        load = KindAwareLoader(lambda *_args: None, SeasonKinds())
        wait = load.sample_waits(config).get(SEASON)
        state = card_page_states(connection, config, [(SEASON, None, None)], PageStateSources(load, lambda *_args: {}))[SEASON]
    # A library not set to compress follows no look, yet its season still says why nothing happens there.
    assert (wait is None) if not enabled else wait is not None and wait.measurement_reasons == ((reason,) if reason else ())
    assert state["key"] == "waiting_for_measurement" and not state["needs_you"]
    assert bool(state["wait_detail"]) == bool(reason)


@pytest.mark.parametrize("approval_scope", [APPROVED_SEASON, "tv/Drama"])
def test_cartoon_kind_can_reuse_a_matching_approved_show_sample(tmp_path: Path, approval_scope: str) -> None:
    kind = "cartoon"
    config = _config(tmp_path)
    calibration = _review_ready(**_approved_on(config, f"{APPROVED_SEASON}/e00.mkv", size_mb=150))
    folders = {APPROVED_SEASON: {key: value for key, value in calibration.items() if not key.startswith("accepted_")}}
    load = _loader(folders, {APPROVED_SEASON: kind, SEASON: kind})
    _finished_sample(config, APPROVED_SEASON)
    with open_db(config.paths.db_path) as connection:
        _completed_and_waiting_seasons(connection)
        connection.execute(series_metadata.update().values(tmdb_genres_json='["Animation"]'))
        for prefix in (APPROVED_SEASON, SEASON):
            _save_probe(connection, prefix, 93)
        connection.commit()
        before = next(row for row in kinds_payload(connection, config, load_calibration_state=load)["kinds"] if row["kind"] == kind)
        assert before["sample_ready"] and before["sample_season"] == APPROVED_SEASON
        folders[APPROVED_SEASON]["review_pairs"] = []
        missing = next(row for row in kinds_payload(connection, config, load_calibration_state=load)["kinds"] if row["kind"] == kind)
        assert not missing["sample_ready"] and missing["sample_status"] == "missing_clips"
        folders[approval_scope] = calibration
        connection.execute(calibration_jobs.update().values(status="completed"))
        connection.commit()
        after = next(row for row in kinds_payload(connection, config, load_calibration_state=load)["kinds"] if row["kind"] == kind)
    assert after["needs_you"] and after["sample_ready"] == (approval_scope == APPROVED_SEASON)
    assert after["sample_season"] == APPROVED_SEASON
    assert after["shows"][0]["sample_season"] == SEASON
    assert kind_sample_candidates([after], [{"prefix": SEASON, "page_state": {"key": "needs_test"}}]) == {}


@pytest.mark.parametrize("status", ["queued", "running", "retry_backoff", "failed", "stopped"])
def test_a_passed_representative_stays_available_while_another_season_needs_work(tmp_path: Path, status: str) -> None:
    config = _config(tmp_path)
    folders = {SEASON: _review_ready(sample_item=_approved_on(config, EPISODE)["sample_item"])}
    load = _loader(folders, {SEASON: LIVE_ACTION, APPROVED_SEASON: LIVE_ACTION})
    _finished_sample(config, SEASON, "2026-10-28T00:00:00+00:00")
    _finished_sample(config, APPROVED_SEASON, "2026-10-29T00:00:00+00:00")
    with open_db(config.paths.db_path) as connection:
        _completed_and_waiting_seasons(connection)
        connection.execute(calibration_jobs.update().where(calibration_jobs.c.prefix == APPROVED_SEASON).values(status=status))
        connection.commit()
        state = card_page_states(connection, config, [(SEASON, None, None)], PageStateSources(load, lambda *_args: {}))[SEASON]
    assert state["key"] == "ready_to_compare" and state["needs_you"]


@pytest.mark.parametrize("status", ["discovered", "promoted"])
def test_window_kind_snapshot_refreshes_genre_changes(tmp_path: Path, status: str) -> None:
    config = _config(tmp_path)
    kinds = SeasonKinds()
    load = KindAwareLoader(lambda *_args: None, kinds)
    assert approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="now")["ok"]
    with open_db(config.paths.db_path) as connection:
        item_id = _content_item(connection, EPISODE, status=status, codec="h264", current_dark=0.5)
        _admit_historical_original(connection, item_id, dark=0.5)
        connection.execute(series_metadata.insert().values(
            series_prefix="tv/Thriller", tmdb_genres_json='["Drama"]', updated_at="now"))
        connection.commit()
        with kind_snapshot(connection, config, load), patch(
                "mediaforce.web.runtime.kind_approvals.season_grouping", side_effect=AssertionError("classified a season again")):
            assert kinds(config, SEASON) == LIVE_ACTION
            approval = effective_production_approval(config, EPISODE, load)
            assert approval is not None and approval.kind == LIVE_ACTION
        connection.execute(series_metadata.update().values(tmdb_genres_json='["Animation"]'))
        with kind_snapshot(connection, config, load):
            assert kinds(config, SEASON) == "unmeasured"
            assert effective_production_approval(config, EPISODE, load) is None
        connection.commit()
        assert kinds(config, SEASON) == "unmeasured"


def test_reused_library_classifications_do_not_retain_kind_approval_or_work_status(tmp_path: Path) -> None:
    config = _config(tmp_path)
    kinds = SeasonKinds()
    load = KindAwareLoader(lambda *_args: None, kinds)
    calculations = LibraryCalculations()
    with open_db(config.paths.db_path) as connection:
        item_id = _content_item(connection, EPISODE, status="discovered", codec="h264", current_dark=0.5)
        _admit_historical_original(connection, item_id, dark=0.5)
        connection.execute(series_metadata.insert().values(series_prefix="tv/Thriller", tmdb_genres_json='["Drama"]', updated_at="now"))
        connection.commit()

        def read_approval() -> Any:
            with calculations.request(connection), kind_snapshot(connection, config, load):
                return effective_production_approval(config, EPISODE, load)

        assert read_approval() is None
        assert approve_kind(config, LIVE_ACTION, APPROVED_SEASON, _approved(config), approved_at="now")["ok"]
        assert read_approval() is not None
        assert stop_kind_approval(config, LIVE_ACTION)
        assert read_approval() is None
        with calculations.request(connection), kind_snapshot(connection, config, load):
            before = kinds_payload(connection, config, load_calibration_state=load)
        _finished_sample(config, SEASON)
        with calculations.request(connection), kind_snapshot(connection, config, load):
            after = kinds_payload(connection, config, load_calibration_state=load)
        assert before != after


def test_scan_during_refresh_does_not_save_older_membership_under_newer_inputs(tmp_path: Path) -> None:
    from mediaforce.library import content_kinds

    config = _config(tmp_path)
    with open_db(config.paths.db_path) as connection:
        item_id = _content_item(connection, EPISODE, status="discovered", codec="h264", current_dark=0.5)
        _admit_historical_original(connection, item_id, dark=0.5)
        connection.execute(series_metadata.insert().values(series_prefix="tv/Thriller", tmdb_genres_json='["Drama"]', updated_at="now"))
    calculations = LibraryCalculations()
    present_items = content_kinds._present_items
    added = False

    def scan_after_read(reader: DBClient, season_prefix: str | None = None) -> Any:
        nonlocal added
        items = present_items(reader, season_prefix)
        if not added:
            added = True
            with open_db(config.paths.db_path) as writer:
                _content_item(writer, f"{SEASON}/new.mkv", status="discovered", codec="h264", current_dark=0.0)
        return items

    with open_db(config.paths.db_path) as connection, patch.object(content_kinds, "_present_items", side_effect=scan_after_read):
        def report() -> dict[str, Any]:
            with calculations.request(connection):
                return content_kinds.season_kind_report(connection, library_types=config.library_type_map, folder_approved=lambda _: False)

        report()
        second = report()
        with LibraryCalculations().request(connection):
            fresh = content_kinds.season_kind_report(connection, library_types=config.library_type_map, folder_approved=lambda _: False)
        assert second == fresh
        assert second["seasons"][0]["episodes"] == 2


def test_the_same_path_finds_its_season_by_the_library_type_it_is_read_with() -> None:
    episode = "media/Show/Season 1/e01.mkv"
    assert [look_group({"media": "tv"}, episode), look_group({"media": "movie"}, episode)] == ["media/Show/Season 1", None]
    assert [look_group({"media": "movie"}, episode), look_group({"media": "tv"}, episode)] == [None, "media/Show/Season 1"]


@pytest.mark.parametrize(("root", "kind"), [("Cinema", "movie"), ("Headset", "other")])
def test_library_lists_an_approved_non_tv_sample_until_its_file_is_finished(tmp_path: Path, root: str, kind: str) -> None:
    config = _config(tmp_path)
    config.raw["media"]["libraries"].append({"key": root, "path": str(tmp_path / root), "type": kind, "availability": "production"})
    path = f"{root}/River/Scenes/Coast.mkv"
    _waiting_episode(config, path, 5000)
    _finished_sample(config, path)
    approval = _approved(config)
    approval["sample_item"]["rel_path"] = path
    sources = PageStateSources(_loader({path: approval}, {}), lambda _config, _prefix: None)
    with open_db(config.paths.db_path) as connection:
        def window(*, library: bool = False) -> dict[str, Any]:
            return app_window_payload(connection, library_types=config.library_type_map, season_cards=[], computers=[], library=library,
                                      controller_storage={}, storage_admits_work=True, observed_at=datetime.now(UTC),
                                      file_sample_cards=lambda titles: library_file_sample_cards(connection, config, sources, titles))

        listed = window(library=True)["approved_not_started"]
        title = "River, Coast" if kind == "movie" else "Coast"
        assert [(entry["prefix"], entry["show"], entry.get("season")) for entry in listed] == [(path, title, None)]
        sources = PageStateSources(_loader({path: _review_ready()}, {}), lambda _config, _prefix: None)
        pending = window()
        assert [entry["prefix"] for entry in pending["samples"]["waiting_on_you"]] == [path]
        assert [row["waiting_sample_prefix"] for row in window(library=True)["biggest_not_started"]] == ([path] if kind == "movie" else [])

        config.raw["media"]["libraries"][-1]["availability"] = "browse_only"
        assert not window()["samples"]["waiting_on_you"]
        config.raw["media"]["libraries"][-1]["availability"] = "production"
        assert [entry["prefix"] for entry in window()["samples"]["waiting_on_you"]] == [path]

        connection.execute(calibration_jobs.update().where(calibration_jobs.c.prefix == path).values(status="running"))
        assert [row["show"] for row in window(library=True)["biggest_not_started"]] == (["River"] if kind == "movie" else [])

        connection.execute(library_items.update().where(library_items.c.rel_path == path).values(status="promoted"))
        assert not window()["samples"]["waiting_on_you"]


@pytest.mark.parametrize("available,start,recover", [(True, "", False), (False, "wake", False), (False, "", True)])
def test_idle_computer_receives_next_season_while_another_finishes(tmp_path: Path, available: bool, start: str, recover: bool) -> None:
    config = _config(tmp_path)
    _waiting_episode(config, EPISODE, 1_000)
    _waiting_episode(config, f"{OTHER_SEASON}/last.mkv", 2_000)
    load = _loader({SEASON: _approved(config), OTHER_SEASON: _approved(config)}, {})
    _encode_job(config, OTHER_SEASON, "running", job_kind="shard")

    computers = [{"available": available, "probe_available": available, "schedule_open": True,
                  "start_command": start, "storage_recovery_available": recover, "capabilities": ["encode_queue"],
                  "max_parallel_encodes": 2, "active_encode_count": 0},
                 {"available": True, "schedule_open": True, "capabilities": ["encode_queue"],
                  "max_parallel_encodes": 1, "active_encode_count": 1}]
    computers[0]["schedule_open"] = False
    assert _next(config, load, computers=computers) is None
    computers[0]["schedule_open"] = True
    chosen = _next(config, load, computers=computers)
    assert chosen is not None and chosen.season == SEASON
    with open_db(config.paths.db_path) as connection:
        assert background_queue_blocker(connection, config, SEASON, library_item_ids=chosen.files, computers=computers) is None
    result, _ = _queue(config, chosen.season, load, only_library_item_ids=chosen.files, persist_jobs=True)
    assert result["ok"], result
    assert _next(config, load, computers=computers) is None


def test_queued_files_cover_only_open_slots_in_libraries_the_computer_can_compress(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.raw["media"]["libraries"].append({"key": "movies", "type": "movie", "path": str(tmp_path / "movies"),
                                            "availability": "production"})
    movie = "movies/Feature.mkv"
    movie_id = _waiting_episode(config, movie, 1_000)
    _waiting_episode(config, EPISODE, 2_000)
    load = _loader({movie: _approved(config), SEASON: _approved(config)}, {})
    computers = [{"available": True, "schedule_open": True, "capabilities": ["encode_queue"],
                  "max_parallel_encodes": 2, "active_encode_count": 1,
                  "allowed_libraries": ["tv"]},
                 {"available": True, "schedule_open": True, "capabilities": ["encode_queue"],
                  "max_parallel_encodes": 1, "active_encode_count": 0,
                  "allowed_libraries": ["movies"]}]
    _encode_job(config, OTHER_SEASON, "queued", job_kind="shard")
    _encode_job(config, "movies/Retry.mkv", "retry_backoff")
    _encode_job(config, "movies/Folder", "queued", job_kind="folder")
    chosen = _next(config, load, computers=computers)
    assert chosen is not None and chosen.files == (movie_id,)
    _encode_job(config, "movies/Another.mkv", "queued")
    with open_db(config.paths.db_path) as connection:
        assert background_queue_blocker(connection, config, movie, library_item_ids=chosen.files, computers=computers)
        assert movie_queue_facts(connection, config, movie, chosen.files, load, now=0, computers=computers)["waits"]
    assert _next(config, load, computers=computers) is None
    computers[0]["active_encode_count"] = 0
    following = _next(config, load, computers=computers)
    assert following is not None and following.season == SEASON
    _encode_job(config, "tv/Thriller", "running", job_kind="shard")
    with open_db(config.paths.db_path) as connection:
        assert background_queue_blocker(connection, config, SEASON, library_item_ids=following.files, computers=computers)
    assert _next(config, load, computers=computers) is None

def test_cartoon_look_covers_another_season_and_keeps_its_source_approval(tmp_path: Path) -> None:
    config = _config(tmp_path)
    source = _approved_on(config, f"{APPROVED_SEASON}/episode.mkv", size_mb=150)
    folders = {APPROVED_SEASON: source}
    load = _loader(folders, {APPROVED_SEASON: "cartoon", SEASON: "cartoon"})
    result = approve_kind_action(config, "cartoon", APPROVED_SEASON, load_calibration_state=load,
                                 kind_of=lambda *_: "cartoon", approved_at="now")
    assert result["ok"]
    other = effective_production_approval(config, EPISODE, load)
    own = effective_production_approval(config, APPROVED_SEASON, load)
    assert other is not None and other.kind == "cartoon"
    assert own is not None and own.calibration == source


def test_failed_season_is_excluded_from_group_sample_and_new_sample_choices(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _finished_sample(config, SEASON)
    with open_db(config.paths.db_path) as connection:
        _completed_and_waiting_seasons(connection)
        connection.execute(calibration_jobs.update().values(status="failed"))
        connection.execute(series_metadata.update().values(tmdb_genres_json='["Animation"]'))
        connection.commit()
        cartoons = next(row for row in kinds_payload(connection, config, load_calibration_state=lambda *_: None)["kinds"]
                        if row["kind"] == "cartoon")
    assert cartoons["sample_season"] is None
    assert all(show["sample_season"] != SEASON for show in cartoons["shows"])
    load = _loader({}, {SEASON: "cartoon"})
    assert SEASON not in load.sample_waits(config)


@pytest.mark.parametrize(("kind", "size_mb", "status", "has_draft"), [
    ("cartoon", 150, "failed", False),
    (LIVE_ACTION, 300, "failed", False),
    (LIVE_ACTION, 300, "completed", True),
])
def test_finished_title_questions_yield_to_the_approved_look_in_the_window_and_queue(
        tmp_path: Path, kind: str, size_mb: int, status: str, has_draft: bool,
) -> None:
    config = _config(tmp_path)
    _finished_sample(config, SEASON)
    source = _approved_on(config, f"{APPROVED_SEASON}/e00.mkv", size_mb=size_mb)
    assert approve_kind(config, kind, APPROVED_SEASON, source, approved_at="2026-10-25T00:00:00Z")["ok"]
    load = _loader({SEASON: _review_ready()} if has_draft else {}, {SEASON: kind})
    with open_db(config.paths.db_path) as connection:
        _completed_and_waiting_seasons(connection)
        connection.execute(series_metadata.update().values(tmdb_genres_json='["Animation"]'))
        _save_probe(connection, SEASON, 90 if kind == "cartoon" else 76)
        probe = connection.execute(select(animation_sorts).where(animation_sorts.c.title == SEASON)).mappings().one()
        connection.execute(library_item_evidence_state.insert().values(
            library_item_id=probe["item_id"], evidence_kind=ANIMATION_PROBE, state="current", policy_hash=ANIMATION_PROBE,
            work_source_fingerprint=probe["source"], work_status="completed", updated_at="2026-10-29T00:00:00Z"))
        connection.execute(calibration_jobs.update().values(status=status))
        connection.commit()
        with kind_snapshot(connection, config, load):
            displayed = card_page_states(connection, config, [(SEASON, None, None)], PageStateSources(load, lambda *_: {}))[SEASON]
    assert not displayed["needs_you"] and displayed["key"] == "ready_to_make"
    result, manifests = _queue(config, SEASON, load)
    assert result["ok"]
    assert manifests[0]["selection"]["production_approval_contract"] == production_approval_contract(source)
    with open_db(config.paths.db_path) as connection:
        connection.execute(calibration_jobs.update().values(finished_at="2026-10-30T00:00:00Z"))
    assert effective_production_approval(config, EPISODE, load) is None


def test_futuramas_passing_sample_at_the_selected_size_leads_other_cartoons(tmp_path: Path) -> None:
    config = _config(tmp_path)
    futurama = "tv/Futurama/Season 7"
    pony = "tv/My Little Pony/Season 2"
    folders = {}
    for season, day in [(futurama, "24"), (pony, "25")]:
        episode = f"{season}/e01.mkv"
        folders[season] = _review_ready(**_approved_on(config, episode, size_mb=150))
        _finished_sample(config, season, f"2026-11-{day}T15:00:00Z")
        with open_db(config.paths.db_path) as connection:
            published = _content_item(connection, episode, status="promoted", codec="av1", current_dark=0)
            _admit_historical_original(connection, published, dark=0.5)
            connection.execute(series_metadata.insert().values(series_prefix=season.rsplit("/", 1)[0],
                                                               tmdb_genres_json='["Animation"]', updated_at="now"))
            _save_probe(connection, season, 93)
            connection.commit()
    with open_db(config.paths.db_path) as connection:
        kind = next(row for row in kinds_payload(connection, config, load_calibration_state=_loader(folders, {}))["kinds"]
                    if row["kind"] == "cartoon")
    assert kind["sample_season"] == futurama and kind["sample_ready"]


def test_cartoons_page_remembers_its_size_without_approving_a_season(tmp_path: Path) -> None:
    config = _config(tmp_path)
    assert choose_kind_size(config, "cartoon", 225)
    with open_db(config.paths.db_path) as connection:
        cartoons = next(row for row in kinds_payload(connection, _config(tmp_path), load_calibration_state=lambda *_: None)["kinds"]
                        if row["kind"] == "cartoon")
    assert cartoons["selected_size_mb"] == 225
    assert cartoons["approval"] is None


def test_redo_waits_for_group_approval_then_plans_from_the_archived_episode(tmp_path: Path) -> None:
    from mediaforce.core.db_tables import season_redos
    from mediaforce.core.utils import content_version_fingerprint
    from mediaforce.execution import resolve_item_quality_source_path, resolve_item_source_path
    from mediaforce.web.runtime.season_redo import stop_redo_season
    from mediaforce.web.runtime.title_choice import set_title_choice

    config = _config(tmp_path)
    config.raw["media"].update(archive_root=str(tmp_path / "Cleanup"), staging_root=str(tmp_path / "staging"),
                               output_container="mkv")
    item_id = _insert_episode(config)
    backup = config.archive_root / EPISODE
    backup.parent.mkdir(parents=True)
    backup.write_bytes(b"original picture")
    plan = tmp_path / "old.json"
    old = {"library_item_id": item_id, "rel_path": EPISODE, "duration_seconds": 1200, "source_size_bytes": backup.stat().st_size,
           "source_path": str(tmp_path / EPISODE), "source_fingerprint": "first-input",
           "content_version_fingerprint": content_version_fingerprint(backup, backup.stat()), "container": ".mkv",
           "video_codec": "h264", "width": 1280, "height": 720, "audio_summary": [], "subtitle_summary": []}
    plan.write_text(json.dumps({"items": [old]}), encoding="utf-8")
    with open_db(config.paths.db_path) as connection:
        connection.execute(season_redos.insert().values(prefix=SEASON, state="marked"))
        connection.execute(staged_artifacts.insert().values(library_item_id=item_id, staging_path="published",
                           archived_source_path=str(backup), manifest_path=str(plan), item_index=0, promoted_at="now", updated_at="now"))
    assert stop_redo_season(config, SEASON)["ok"]
    assert not stop_redo_season(config, OTHER_SEASON)["ok"]
    load = _loader({SEASON: _approved(config)}, {SEASON: "cartoon"})
    waiting, _ = _queue(config, SEASON, load, only_library_item_ids=[item_id], season_redo=True)
    assert waiting.get("code") == "cartoon_approval_needed"
    assert approve_kind(config, "cartoon", SEASON, _approved_on(config, EPISODE, size_mb=150), approved_at="now")["ok"]
    show = SEASON.rsplit("/", 1)[0]
    assert set_title_choice(config, show, True)["ok"]
    refused, _ = _queue(config, SEASON, load, only_library_item_ids=[item_id], season_redo=True)
    assert not refused["ok"]
    assert set_title_choice(config, show, False)["ok"]
    queued, manifests = _queue(config, SEASON, load, only_library_item_ids=[item_id], season_redo=True)
    assert queued["ok"], queued
    [item] = manifests[0]["items"]
    assert item["redo_season"] == SEASON
    assert item["video_codec"] == "h264"
    from mediaforce.library.season_redo import backup_encode_host

    mounted = {"mode": "ssh", "host": "test.invalid", "media_access": "mounted", "staging_root": "/remote/staging"}
    chosen = backup_encode_host(mounted, [item])
    assert chosen["media_access"] == "stream"
    assert backup_encode_host(mounted, [{}]) == mounted
    assert resolve_item_source_path(config, item, host=chosen) == backup
    assert resolve_item_source_path(config, item) == backup
    assert resolve_item_quality_source_path(config, item, host={"media_access": "stream"}) == backup


def test_pending_cartoon_redo_cannot_queue_after_the_season_measures_as_live_action(tmp_path: Path) -> None:
    from mediaforce.core.db_tables import season_redos
    from mediaforce.web.runtime.app_item import item_payload

    config = _config(tmp_path)
    item_id = _insert_episode(config)
    assert approve_kind(config, "cartoon", SEASON, _approved_on(config, EPISODE, size_mb=150), approved_at="now")["ok"]
    with open_db(config.paths.db_path) as connection:
        connection.execute(season_redos.insert().values(prefix=SEASON, state="stopped"))
        connection.execute(series_metadata.insert().values(series_prefix=SEASON.rsplit("/", 1)[0], tmdb_genres_json='["Animation"]', updated_at="now"))
        _save_probe(connection, SEASON, 80)
    result, manifests = _queue(config, SEASON, _loader({}, {}), only_library_item_ids=[item_id], season_redo=True)
    assert not result["ok"] and not manifests
    page = item_payload(config, SEASON, sound=lambda _: None)
    assert page and page["season_redo"]["start_blocker"] == result["message"]
    assert page["season_redo"]["state"] == "stopped"


def test_stopping_one_season_leaves_running_episodes_and_other_seasons_alone(tmp_path: Path) -> None:
    from mediaforce.core.db_tables import season_redos
    from mediaforce.web.runtime.season_redo import stop_redo_season

    config = _config(tmp_path)
    with open_db(config.paths.db_path) as connection:
        connection.execute(season_redos.insert().values(prefix=SEASON, state="marked"))
    queued = _encode_job(config, SEASON, "retry_backoff")
    running = _encode_job(config, SEASON, "running")
    other = _encode_job(config, SEASON + "0", "queued")
    assert stop_redo_season(config, SEASON)["ok"]
    with open_db(config.paths.db_path) as connection:
        states = dict(connection.execute(select(encode_jobs.c.job_id, encode_jobs.c.status)).all())
    assert states == {queued: "stopped", running: "running", other: "queued"}


def test_unavailable_original_waits_for_the_owners_keep_before_cleanup(tmp_path: Path) -> None:
    from mediaforce.core.db_tables import season_redos
    from mediaforce.web.runtime.season_redo import keep_unavailable_redo, stop_redo_season

    config = _config(tmp_path)
    config.raw["media"].update(archive_root=str(tmp_path / "Cleanup"), staging_root=str(tmp_path / "staging"), output_container="mkv")
    item_id = _insert_episode(config)
    with open_db(config.paths.db_path) as connection:
        connection.execute(season_redos.insert().values(prefix=SEASON, state="marked"))
        connection.execute(staged_artifacts.insert().values(library_item_id=item_id, staging_path="unavailable",
                           manifest_path=str(tmp_path / "missing-plan.json"), item_index=0, promoted_at="now", updated_at="now"))
    assert stop_redo_season(config, SEASON)["ok"]
    assert not keep_unavailable_redo(config, SEASON, item_id)["ok"]
    assert approve_kind(config, "cartoon", SEASON, _approved_on(config, EPISODE, size_mb=150), approved_at="now")["ok"]
    result, _ = _queue(config, SEASON, _loader({}, {}), only_library_item_ids=[item_id], season_redo=True)
    assert not result["ok"]
    assert keep_unavailable_redo(config, SEASON, item_id)["ok"]
    with open_db(config.paths.db_path) as connection:
        assert not connection.execute(select(season_redos)).first()
        assert connection.execute(select(staged_artifacts.c.promoted_at)).scalar_one()
