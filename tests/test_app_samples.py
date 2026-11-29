import asyncio
import json
from collections.abc import Collection, Mapping
from typing import Any, cast

import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request
from starlette.routing import Route

from mediaforce.core.config import MediaforceConfig
from mediaforce.tuning.compression_intent import compression_intent_options, compression_intent_from_payload
from mediaforce.tuning.size_goals import DECIMAL_MEGABYTE_BYTES, measured_followup_request, operator_intent_from_policy, sample_goal_request
from mediaforce.web.routes.app_window import register_app_window_routes
from mediaforce.web.runtime import folder_actions
from mediaforce.web.runtime.app_samples import SAMPLE_REMAKE_LIMIT, approve_sample, make_sample, sample_facts, \
    kind_sample_candidates, prepare_waiting_samples, samples_to_remake, start_compressing, with_first_sample_question, SampleStartWait, SamplePreparations

PREFIX = "tv/Lucifer/Season 2"


def _option(key: str, megabytes: float, *, mode: str = "normalized") -> dict[str, Any]:
    return {
        "key": key,
        "requires_explicit_selection": False,
        "operator_intent": {
            "schema_version": 2,
            "size_goal": {"mode": mode, "value_mb": 300.0, "reference_runtime_minutes": 45.0},
            "resolution": {"mode": "source", "max_height": None},
            "compression_intent": {"schema_version": 1, "level": "balanced", "confirmed": True},
        },
        "resolved_size_goal": {"target_size_mb": megabytes, "target_size_bytes": int(megabytes * 1_000_000)},
    }


def _clip(path: str, at: float, size: int) -> dict[str, Any]:
    return {"path": path, "timestamp_seconds": at, "duration_seconds": 10.0, "size_bytes": size, "audio": None}


def _folder(**fields: Any) -> dict[str, Any]:
    return {
        "prefix": PREFIX,
        "summary": {"item_count": 18, "total_size_bytes": 69_000_000_000},
        "lifecycle": {"eligible_candidate_count": 16, "eligible_size_bytes": 60_000_000_000},
        "sample_item": {"source_size_bytes": 3_853_264_012},
        "calibration": {
            "draft_hash": "draft-1",
            "browser_review_ready": True,
            "sample_result": {"predicted_total_size_bytes": 296_440_462},
            "review_pairs": [
                {"source_clip": _clip("/review-media/a/source.mp4", 600.0, 9_000_000),
                 "preview_clip": _clip("/review-media/a/preview.mp4", 600.0, 700_000),
                 "compare_clip": _clip("/review-media/a/compare.mkv", 600.0, 1)},
                {"source_clip": _clip("/review-media/b/source.mp4", 1200.0, 9_000_000), "preview_clip": {}},
            ],
        },
        "size_target_analysis": {"status": "over_target", "budget_bytes": 293_736_333,
                                 "predicted_total_size_bytes": 400_000_000, "predicted_to_budget_ratio": 1.36},
        "resolved_operator_intent": {
            "size_goal": {"target_size_bytes": 293_736_333},
            "request": _option("current", 293.736)["operator_intent"],
        },
        "size_goal_options": [_option("recommended", 293.736), _option("smaller", 220.3), _option("legacy", 100, mode="ambiguous")],
        "compression_intent_options": [
            {"key": "reference", "title": "Preserve the reference", "selected": False, "compression_intent": {"schema_version": 1, "level": "reference", "confirmed": True}},
            {"key": "balanced", "title": "Balance size and detail", "selected": True, "compression_intent": {"schema_version": 1, "level": "balanced", "confirmed": True}},
        ],
        **fields,
    }


def _status(key: str = "ready_to_compare", action: str | None = "review_sample", failure: str | None = None) -> dict[str, Any]:
    return {"page_state": {"key": key, "primary_action": action, "failure": failure}}


def _route(app: FastAPI, path: str, method: str) -> Any:
    return next(
        route.endpoint for route in app.routes
        if isinstance(route, Route) and route.path == path and method in (route.methods or set())
    )


def _post(endpoint: Any, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload).encode()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [(b"content-type", b"application/json")]}, receive)
    response = asyncio.run(endpoint(PREFIX, request))
    return response.status_code, json.loads(response.body)


def test_facts_offer_only_playable_moments_and_the_sizes_that_can_be_chosen() -> None:
    facts = sample_facts(_folder(), _status())

    assert (facts["show"], facts["season"], facts["state"], facts["action"]) == ("Lucifer", 2, "ready_to_compare", "review_sample")
    assert facts["moments"] == [{
        "at_seconds": 600.0,
        "original": {"url": "/review-media/a/source.mp4", "size_bytes": 9_000_000, "moment_bytes": None},
        "sample": {"url": "/review-media/a/preview.mp4", "size_bytes": 700_000, "moment_bytes": None},
    }]
    assert (facts["episode_bytes"], facts["estimated_episode_bytes"]) == (3_853_264_012, 296_440_462)
    assert (facts["season_bytes"], facts["season_episode_count"], facts["goal_bytes"]) == (60_000_000_000, 16, 293_736_333)
    assert [choice["key"] for choice in facts["size_choices"]] == ["recommended", "smaller"]
    assert facts["balance_choices"] == [
        {"key": "reference", "label": "Preserve the reference", "detail": "", "selected": False},
        {"key": "balanced", "label": "Balance size and detail", "detail": "", "selected": True},
    ]

    not_playable = _folder(calibration={**_folder()["calibration"], "browser_review_ready": False})
    unavailable = sample_facts(not_playable, _status("needs_help", "make_sample", "missing_clips"))
    assert not unavailable["moments"]
    assert not unavailable["size_choices"]


def test_player_sizes_follow_the_saved_encode_and_original_runtime() -> None:
    folder = _folder()
    calibration = folder["calibration"]
    calibration["sample_item"] = {"source_size_bytes": 300_000_000, "duration_seconds": 1200}
    pair = calibration["review_pairs"][0]
    pair["preview_clip"]["production_size_bytes"] = 250_000
    moment = sample_facts(folder, _status())["moments"][0]
    assert moment["original"]["moment_bytes"] == 2_500_000
    assert moment["sample"]["moment_bytes"] == 250_000


def test_sample_coverage_comes_from_the_reviewed_sample_not_todays_selection() -> None:
    saved_selection = {"coverage": {"candidate_item_count": 106, "measured_item_count": 1, "untested_groups": [{"label": "Season 3"}]},
                       "coverage_summary": "Tested 1 of 106 files. Not yet tested: Season 3."}
    current_selection = {"coverage_summary": "Tested 1 of 1 file. No season, video format, or resolution here is untested."}
    folder = _folder(
        prefix="shows/House", media_scope={"domain": "tv"},
        representative_selection=current_selection,
        sample_item={"representative_selection": current_selection},
        calibration={**_folder()["calibration"], "sample_item": {"representative_selection": saved_selection}},
    )
    assert sample_facts(folder, _status())["coverage_summary"] == "Tested 1 of 106 episodes. Not yet tested: Season 3."
    folder["calibration"]["sample_item"] = {"source_size_bytes": 1}
    assert sample_facts(folder, _status())["coverage_summary"] is None
    folder["calibration"].pop("sample_item")
    assert sample_facts(folder, _status())["coverage_summary"] is None


def test_the_real_approval_check_refuses_a_changed_draft_and_asks_again_for_an_important_change(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(folder_actions, "production_action_blocker", lambda *_args: None)
    calibration = {
        "draft_hash": "draft-1",
        "policy": {"video": {"target_vmaf": 90.0}},
        "sample_item": {"resolved_policy": {"video": {"target_vmaf": 95.0}}},
    }

    def save_profile(prefix: str, high_impact: bool, size_tradeoff: bool, draft_hash: str, _token: str) -> dict[str, Any]:
        def unused(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("approval went past the confirmation it needed")

        return folder_actions.save_profile_action(
            cast(MediaforceConfig, None), prefix, now_iso=unused, load_sample_item=unused, load_calibration_state=lambda *_args: dict(calibration),
            calibration_draft_hash=unused, save_calibration_state=unused, load_advice_state=unused,
            record_visual_approval_artifact=unused, merge_advice_state=unused, upsert_override=unused,
            confirm_high_impact=high_impact, confirm_size_tradeoff=size_tradeoff, reviewed_draft_hash=draft_hash,
            require_reviewed_draft=True,
        )

    def approve(confirm: Collection[str], draft_hash: str) -> dict[str, Any]:
        return approve_sample(PREFIX, confirm, draft_hash, save_profile=save_profile, queue_encode=lambda *_args: {})

    assert approve(set(), "draft-1")["code"] == "confirm_high_impact"
    assert approve({"high_impact"}, "a draft replaced since")["code"] == "sample_changed"
    assert approve({"high_impact"}, "")["code"] == "sample_changed"


@pytest.mark.parametrize("saved_level,confirmed,shown", [
    ("reference", True, "reference"), ("transparent", True, "perceptual_floor"),
    ("reference", False, None), ("", False, None),
])
def test_failed_sample_shows_the_balance_its_saved_retry_will_use(saved_level: str, confirmed: bool, shown: str | None) -> None:
    folder = _folder()
    if shown == "perceptual_floor":
        folder["compression_intent_options"].append({
            "key": "perceptual_floor", "title": "Smallest that still looks good", "selected": False,
            "compression_intent": {"schema_version": 1, "level": "perceptual_floor", "confirmed": True},
        })
    failed = {
        **_status("needs_help", "retry_sample"),
        "retryable_sample_job": {"policy": {"video": {
            "compression_intent_schema_version": 1, "compression_intent": saved_level,
            "compression_intent_confirmed": confirmed,
        }}},
    }
    choices = sample_facts(folder, failed)["balance_choices"]
    assert [choice["key"] for choice in choices if choice["selected"]] == ([shown] if shown else [])


def test_approving_or_starting_compressing_queues_the_season_and_says_when_it_did_not() -> None:
    saved: list[tuple[Any, ...]] = []
    queued: list[tuple[Any, ...]] = []

    def endpoint(save_result: Any, queue_result: Any, action: str = "approve") -> Any:
        def save(*args: Any) -> dict[str, Any]:
            saved.append(args)
            if isinstance(save_result, Exception):
                raise save_result
            return save_result

        def queue(*args: Any) -> dict[str, Any]:
            queued.append(args)
            if isinstance(queue_result, Exception):
                raise queue_result
            return queue_result

        app = FastAPI()
        register_app_window_routes(
            app, main_window_payload=dict, tv_shows_payload=dict, movies_payload=dict, other_media_payload=dict,
            sample_payload=lambda _prefix: None,
            make_sample_action=lambda *_args: {},
            approve_sample_action=lambda prefix, confirm, draft_hash, scope: approve_sample(
                prefix, confirm, draft_hash, save_profile=save, queue_encode=queue, scope=scope,
            ),
            compress_season_action=lambda prefix: start_compressing(prefix, queue_encode=queue),
        )
        return _route(app, f"/api/app/samples/{{prefix:path}}/{action}", "POST")

    ok = {"ok": True}
    watched = {"reviewed_draft_hash": "draft-1", "approval_scope": "season"}
    assert _post(endpoint(ok, ok), {"confirm": ["size_tradeoff", 7], **watched}) == (
        200, {"ok": True, "compressing": True, "reason": None},
    )
    assert saved[-1] == (PREFIX, False, True, "draft-1", "")
    assert _post(endpoint(ok, ok), {"reviewed_draft_hash": "draft-1"})[1]["ok"]
    assert _post(endpoint(folder_actions.ReviewedDraftChanged(), ok), watched) == (
        409, {"ok": False, "code": "sample_changed", "message": folder_actions.ReviewedDraftChanged().detail},
    )
    assert _post(endpoint(ok, {"ok": False, "code": "encode_already_active"}), watched)[1]["compressing"] is True
    assert _post(endpoint(ok, HTTPException(409, "No computer.")), watched) == (
        200, {"ok": True, "compressing": False, "reason": None, "message": "No computer."},
    )
    size_guard = folder_actions.ApprovalNeedsConfirmation("size_tradeoff", "Missed the goal.")
    assert _post(endpoint(size_guard, ok), watched) == (409, {"ok": False, "code": "confirm_size_tradeoff", "message": size_guard.detail})
    assert _post(endpoint(HTTPException(400, "No sample."), ok), watched) == (409, {"ok": False, "code": "refused", "message": "No sample."})
    assert _post(endpoint({"ok": False}, ok), watched) == (409, {"ok": False, "code": "refused"})

    queued.clear()
    compress = asyncio.run(endpoint(None, ok, "compress")(PREFIX))
    assert (compress.status_code, json.loads(compress.body)) == (200, {"ok": True, "compressing": True, "reason": None})
    assert queued == [(PREFIX, folder_actions.APPROVED_SAMPLE_NOTES, False, False, "")]
    for refusal, reason in [
        ({"ok": False, "code": "free_space_reserve"}, "free_space_reserve"),
        (folder_actions.QueueNeedsChoice("confirm_compression_goal", "Choose a goal."), "confirm_compression_goal"),
    ]:
        refused = asyncio.run(endpoint(None, refusal, "compress")(PREFIX))
        expected_message = {"message": refusal.detail} if isinstance(refusal, HTTPException) else {}
        assert json.loads(refused.body) == {"ok": True, "compressing": False, "reason": reason, **expected_message}


def test_a_second_request_during_preparation_leaves_the_first_request_in_charge() -> None:
    preparing = SamplePreparations()

    def prepare() -> dict[str, Any]:
        assert PREFIX in preparing
        assert not preparing.run(PREFIX, lambda: pytest.fail("started the same sample twice"))["ok"]
        assert preparing.run("other season", lambda: {"ok": True})["ok"]
        raise ValueError("preparation stopped")

    with pytest.raises(ValueError, match="preparation stopped"):
        preparing.run(PREFIX, prepare)
    assert PREFIX not in preparing
    assert preparing.run(PREFIX, lambda: {"ok": True})["ok"]


@pytest.mark.parametrize("blocked", [False, True])
def test_make_sample_keeps_the_reason_preparation_stopped(blocked: bool) -> None:
    reason = "The sample computer is outside its work window."

    def tune(*_args: Any) -> dict[str, Any]:
        if blocked:
            raise HTTPException(400, reason)
        return {"ok": False, "message": reason}

    result = make_sample(_folder(), _status("needs_help", "make_sample"), None, ai_tune=tune, retry_saved=tune)
    assert result["ok"] is False
    assert result.get("message") == reason


@pytest.mark.parametrize("action", ["retry_sample", "review_sample"])
def test_new_sample_uses_the_offered_size_when_an_old_sample_has_no_budget(action: str) -> None:
    folder = _folder(resolved_operator_intent={}, size_target_analysis={})
    status = {**_status(action=action), "retryable_sample_job": {"policy": {"video": {"max_height": 720}}}}
    calls: list[tuple[Any, ...]] = []
    result = make_sample(folder, status, None, ai_tune=lambda *args: calls.append(args) or {"ok": True},
                         retry_saved=lambda *_: {"ok": False})
    assert result["ok"]
    intent = calls[0][3]
    assert intent["size_goal"] == folder["size_goal_options"][0]["operator_intent"]["size_goal"]
    if action == "retry_sample":
        assert intent["resolution"]["max_height"] == 720


def test_new_group_size_resamples_the_preferred_cartoon_before_another_show() -> None:
    fut = "tv/Futurama/Season 7"
    other = "tv/Another show/Season 1"
    cards: list[dict[str, Any]] = [{"prefix": fut, "page_state": {"key": "ready_to_compare"}},
             {"prefix": other, "page_state": {"key": "needs_test"}}]
    group = {"kind": "cartoon", "selected_size_mb": 225, "shows": [{"sample_season": fut}, {"sample_season": other}]}
    states = {card["prefix"]: card for card in cards}
    prepared = []
    prepare_waiting_samples(cards, [group], load_payloads=lambda prefix: ({"prefix": prefix}, states[prefix]),
                            failed_in_a_row=lambda _: 0, make=lambda *_: pytest.fail("used season settings"),
                            make_group=lambda kind, folder, _: prepared.append((kind, folder["prefix"])) or {"ok": True})
    assert prepared == [("cartoon", fut)]


def test_group_sample_replaces_the_seasons_old_budget_with_its_normalized_goal() -> None:
    folder = _folder(
        sample_item={"duration_seconds": 1350}, stream_budget_ledger={"size_goal": {"normalized_track_extra_bytes": 50_000_000}},
    )
    calls: list[tuple[Any, ...]] = []
    result = make_sample(folder, _status(action="retry_sample"), None, group_size_mb=150,
                         ai_tune=lambda *args: calls.append(args) or {"ok": True},
                         retry_saved=lambda *_: pytest.fail("retried the season's old budget"))
    assert result["ok"]
    goal = calls[0][3]["size_goal"]
    assert (goal["mode"], goal["value_mb"], goal["reference_runtime_minutes"]) == ("normalized", 150, 45)
    assert "125 MB" in calls[0][1]


def test_making_a_sample_retries_the_saved_request_or_asks_at_the_chosen_size() -> None:
    calls: list[tuple[Any, ...]] = []

    def make(folder: dict[str, Any], status: dict[str, Any], size: str | None, balance: str | None = None) -> dict[str, Any]:
        return make_sample(
            folder, status, size, balance,
            ai_tune=lambda *args: calls.append(("new", *args)) or {"ok": True},
            retry_saved=lambda *args: calls.append(("retry", *args)) or {"ok": True},
        )

    assert make(_folder(), _status("needs_help", "retry_sample"), None) == {"ok": True, "code": None}
    assert calls.pop() == ("retry", PREFIX, "", "")

    assert make(_folder(), _status("needs_help", "choose_size"), None) == {"ok": False, "code": "choose_size"}
    assert make(_folder(), _status(), "smaller")["ok"] is True
    kind, prefix, note, host, intent, _token = calls.pop()
    assert (kind, prefix, host) == ("new", PREFIX, "")
    assert "220 MB" in note and "300.0" not in note
    assert intent["compression_intent"] == {"schema_version": 1, "level": "balanced", "confirmed": True}

    assert make(_folder(), _status(), "smaller", "reference")["ok"] is True
    assert calls.pop()[4]["compression_intent"] == {
        "schema_version": 1, "level": "reference", "confirmed": True,
    }
    assert make(_folder(), _status(), None, "reference")["ok"] is True
    _kind, _prefix, note, _host, intent, _token = calls.pop()
    assert intent["compression_intent"]["level"] == "reference"
    assert intent["size_goal"] == _folder()["resolved_operator_intent"]["request"]["size_goal"]
    assert make(_folder(resolved_operator_intent={}), _status(), None, "reference") == {
        "ok": False, "code": "choose_size",
    }

    assert make(_folder(), _status(), "smaller", "not-offered") == {"ok": False, "code": "choose_balance"}
    assert calls == []

    assert make(_folder(), _status(), None)["ok"] is True
    _kind, _prefix, note, _host, intent, _token = calls.pop()
    assert "294 MB" in note and "1.4 times" in note
    assert intent == _folder()["resolved_operator_intent"]["request"]

    assert make(_folder(), _status("needs_help", "make_sample", "missing_clips"), None)["ok"] is True
    _kind, _prefix, note, _host, intent, _token = calls.pop()
    assert "294 MB" in note and intent["compression_intent"]["confirmed"] is True

    # A season that never chose its balance is made as close to its size goal as still looks right.
    unchosen = _folder(compression_intent_options=[
        {"key": "reference", "title": "Preserve the reference", "selected": False, "compression_intent": {"level": "reference"}},
        {"key": "balanced", "title": "Balance size and detail", "selected": False, "compression_intent": {"level": "balanced"}},
    ])
    assert make(unchosen, _status("needs_help", "make_sample", "missing_clips"), None)["ok"] is True
    assert calls.pop()[4]["compression_intent"]["level"] == "balanced"
    assert make(_folder(compression_intent_options=[]), _status(), "smaller") == {"ok": False, "code": "choose_balance"}


    # A saved request that can no longer run is asked for anew rather than refused.
    refused_retry = make_sample(
        _folder(), _status("needs_help", "retry_sample"), None,
        ai_tune=lambda *args: calls.append(("new", *args)) or {"ok": True},
        retry_saved=lambda *args: calls.append(("retry", *args)) or {"ok": False},
    )
    assert refused_retry == {"ok": True, "code": None}
    assert [call[0] for call in calls] == ["retry", "new"]
    calls.clear()

    failed = {
        **_status("needs_help", "retry_sample"),
        "retryable_sample_job": {"policy": {"video": {
            "size_goal_schema_version": 1, "size_goal_mode": "absolute", "size_goal_source": "operator",
            "target_size_mb": 225, "resolution_intent_mode": "max_height", "max_height": 720,
        }}, "sample_item": {"duration_seconds": 1800}},
    }
    assert make(_folder(), failed, None, "reference")["ok"] is True
    intent = calls.pop()[4]
    assert intent["compression_intent"]["level"] == "reference"
    assert intent["size_goal"]["value_mb"] == failed["retryable_sample_job"]["policy"]["video"]["target_size_mb"]
    assert intent["resolution"]["max_height"] == failed["retryable_sample_job"]["policy"]["video"]["max_height"]

    assert make(_folder(resolved_operator_intent={}), _status(), None)["ok"] is True
    _kind, _prefix, note, _host, intent, _token = calls.pop()
    assert "1.4 times" in note
    assert intent is None

    failed["retryable_sample_job"]["policy"]["video"]["resolution_intent_mode"] = "ambiguous"
    assert make(_folder(), failed, None, "reference") == {"ok": False, "code": "choose_size"}
    assert calls == []
    failed["retryable_sample_job"]["policy"]["video"].update({
        "resolution_intent_mode": "source", "size_goal_mode": "normalized", "target_runtime_minutes": 45,
    })
    assert make(_folder(sample_item={"duration_seconds": 3600}), failed, None, "reference")["ok"] is True
    _kind, _prefix, note, _host, intent, _token = calls.pop()
    saved_policy = failed["retryable_sample_job"]["policy"]["video"]
    resolved = operator_intent_from_policy(saved_policy).size_goal.resolve(3600)
    assert note == sample_goal_request({"operator_intent": intent, "resolved_size_goal": {
        "target_size_mb": (resolved.target_size_bytes or 0) / DECIMAL_MEGABYTE_BYTES,
    }})

    failed["retryable_sample_job"]["policy"]["video"].update({
        "compression_intent_schema_version": 1, "compression_intent": "reference", "compression_intent_confirmed": True,
    })
    refused_saved = make_sample(
        _folder(sample_item={"duration_seconds": 3600}), failed, None,
        ai_tune=lambda *args: calls.append(("new", *args)) or {"ok": True}, retry_saved=lambda *_args: {"ok": False},
    )
    assert refused_saved["ok"]
    assert calls.pop()[4] == operator_intent_from_policy(saved_policy).request_payload()
    assert calls == []

    def computer_gone(*_args: Any) -> dict[str, Any]:
        raise HTTPException(status_code=409, detail="That computer is gone.")

    assert make_sample(
        _folder(), _status("needs_help", "retry_sample"), None,
        ai_tune=lambda *args: calls.append(("new", *args)) or {"ok": True}, retry_saved=computer_gone,
    ) == {"ok": True, "code": None}
    assert [call[0] for call in calls] == ["new"]
    calls.clear()
    assert make(_folder(), _status(), "a size that is not offered") == {"ok": False, "code": "choose_size"}
    assert calls == []


@pytest.mark.parametrize("under_target", [False, True])
def test_changing_a_reviewed_samples_balance_keeps_measured_direction_for_the_new_balance(under_target: bool) -> None:
    folder = _folder()
    folder["compression_intent_options"] = compression_intent_options(compression_intent_from_payload({
        "schema_version": 1, "level": "reference", "confirmed": True,
    }))
    analysis = folder["size_target_analysis"]
    if under_target:
        analysis.update({"status": "under_target", "predicted_total_size_bytes": 100_000_000})
    calls: list[tuple[Any, ...]] = []
    chosen = next(choice for choice in folder["compression_intent_options"] if choice["key"] == "perceptual_floor")
    assert make_sample(
        folder, _status(), None, chosen["key"],
        ai_tune=lambda *args: calls.append(args) or {"ok": True}, retry_saved=lambda *_args: {"ok": True},
    )["ok"]
    assert calls[-1][1] == measured_followup_request(analysis, accepts_under_target=chosen["accepts_under_target_result"])
    assert calls[-1][3]["compression_intent"] == chosen["compression_intent"]


def _four_k(keeps: bool = False) -> dict[str, Any]:
    """A season whose sample episode is 4K, in a library whose tallest picture is 1080p."""
    resolution = {"mode": "source", "max_height": None} if keeps else {"mode": "max_height", "max_height": 1080}
    folder = _folder(sample_item={"source_size_bytes": 3_853_264_012, "height": 2160}, tallest_picture=1080)
    for option in folder["size_goal_options"]:
        option["operator_intent"]["resolution"] = resolution
    folder["resolved_operator_intent"] = {**folder["resolved_operator_intent"], "resolution": resolution,
                                          "request": {**folder["resolved_operator_intent"]["request"], "resolution": resolution}}
    return folder


@pytest.mark.parametrize("keeps", [False, True])
def test_a_4k_season_offers_keeping_4k_or_bringing_it_down_and_the_sample_is_made_at_that_height(keeps: bool) -> None:
    calls: list[tuple[Any, ...]] = []

    def make(folder: dict[str, Any], status: dict[str, Any], chosen_size: str | None, keep_height: bool | None) -> dict[str, Any]:
        return make_sample(folder, status, chosen_size, ai_tune=lambda *args: calls.append(args) or {"ok": True},
                           retry_saved=lambda *args: {"ok": True}, keep_full_height=keep_height)

    four_k = _four_k(keeps)
    assert sample_facts(four_k, _status())["picture"] == {"source_height": 2160, "limit": 1080, "keeps_full_height": keeps}
    assert sample_facts(_folder(tallest_picture=1080, sample_item={"height": 1080}), _status())["picture"] is None
    assert sample_facts(_folder(tallest_picture=0, sample_item={"height": 2160}), _status())["picture"] is None

    kept = {"mode": "source", "max_height": None}
    brought_down = {"mode": "max_height", "max_height": 1080}
    # Without a choice the season's own height stands, whichever size is picked; a choice decides it.
    for size, keep, resolution in [(None, None, kept if keeps else brought_down), ("smaller", None, kept if keeps else brought_down),
                                   ("smaller", True, kept), (None, False, brought_down)]:
        assert make(four_k, _status("needs_help", "make_sample", "missing_clips"), size, keep)["ok"] is True
        note, intent = calls[-1][1], calls[-1][3]
        assert intent["resolution"] == resolution
        assert ("1080p" in note) == (resolution == brought_down)
    # Making a reviewed sample again at the other height asks for it rather than repeating the measured request.
    assert make(four_k, _status(), None, not keeps)["ok"] is True
    assert calls[-1][3]["resolution"] == (brought_down if keeps else kept)
    assert make(four_k, _status(), None, keeps)["ok"] is True
    assert calls[-1][3]["resolution"] == (kept if keeps else brought_down) and "1.4 times" in calls[-1][1]
    # A season that is not taller than the limit ignores the choice.
    assert make(_folder(tallest_picture=1080), _status("needs_help", "make_sample", "missing_clips"), "smaller", True)["ok"]
    assert calls[-1][3]["resolution"] == _option("smaller", 1)["operator_intent"]["resolution"]


def test_native_make_route_forwards_the_chosen_size_and_balance() -> None:
    calls: list[tuple[str, str | None, str | None, bool | None]] = []
    app = FastAPI()
    register_app_window_routes(
        app, main_window_payload=dict, tv_shows_payload=dict, movies_payload=dict, other_media_payload=dict,
        sample_payload=lambda _prefix: None,
        make_sample_action=lambda prefix, size, balance, keep: calls.append((prefix, size, balance, keep)) or {"ok": True},
        approve_sample_action=lambda *_args: {}, compress_season_action=lambda _prefix: {},
    )
    endpoint = _route(app, "/api/app/samples/{prefix:path}/make", "POST")
    assert _post(endpoint, {"size": "smaller", "balance": "reference", "keep_full_height": True}) == (200, {"ok": True})
    assert _post(endpoint, {"keep_full_height": "yes"}) == (200, {"ok": True})
    assert calls == [(PREFIX, "smaller", "reference", True), (PREFIX, None, None, None)]


def test_a_running_sample_says_when_it_should_be_ready_only_when_comparable_samples_tell() -> None:
    def running(estimate: dict[str, Any] | None, key: str = "making_test") -> dict[str, Any]:
        return {**_status(key, None), "exact_calibration_job": {"progress": {"estimate": estimate}}}

    assert sample_facts(_folder(), running({"remaining_seconds_low": 600, "remaining_seconds_high": 1500}))["ready_in_seconds"] == 1500
    assert sample_facts(_folder(), running(None))["ready_in_seconds"] is None
    # A sample that waits for a computer has no start yet to count from.
    assert sample_facts(_folder(), running({"remaining_seconds_high": 1500}, "sample_waiting"))["ready_in_seconds"] is None


def test_a_sample_that_needs_making_again_is_made_again_until_it_fails_too_often() -> None:
    def card(prefix: str, action: str, failure: str | None, key: str = "needs_help", recovery: str | None = "test") -> dict[str, Any]:
        return {"prefix": prefix, "page_state": {"key": key, "recovery_kind": recovery, "primary_action": action,
                                                 "failure": failure}}

    failures = {"tv/Failing/Season 1": SAMPLE_REMAKE_LIMIT, "tv/Failed once/Season 1": 1}
    cards = [
        card("tv/Clips gone/Season 1", "make_sample", "missing_clips"),
        card("tv/Failed once/Season 1", "retry_sample", "restarted"),
        card("tv/Failing/Season 1", "retry_sample", "unexplained"),
        card("tv/Stopped/Season 1", "make_sample", "stopped"),
        card("tv/Too small/Season 1", "choose_size", "bound_exhausted"),
        card("tv/Season encode/Season 1", "retry_encode", "unexplained", recovery="season"),
        card("tv/Watch it/Season 1", "review_sample", None, key="ready_to_compare", recovery=None),
    ]
    assert samples_to_remake(cards, lambda prefix: failures.get(prefix, 0)) == [
        "tv/Clips gone/Season 1", "tv/Failed once/Season 1",
    ]


def test_repeated_refusal_before_a_sample_job_exists_surfaces_the_missing_comparison() -> None:
    status = _status("needs_help", "make_sample", "missing_clips")
    status["page_state"]["recovery_kind"] = "test"
    cards = [{"prefix": PREFIX, **status}]

    def sweep(previous: dict[str, SampleStartWait]) -> dict[str, SampleStartWait]:
        return prepare_waiting_samples(cards, [], load_payloads=lambda _: (_folder(), status), failed_in_a_row=lambda _: 0,
                                       make=lambda *_: {"ok": False}, previous=previous)

    first = sweep({})
    assert samples_to_remake(cards, lambda _: 0, start_waits=first) == [PREFIX]
    assert not samples_to_remake(cards, lambda _: 0, start_waits=sweep(first))


@pytest.mark.parametrize("scope", ["live_action", "season", "cartoon"])
def test_representative_approval_uses_the_explicit_reviewed_scope(scope: str) -> None:
    calls: list[str] = []
    result = approve_sample(
        PREFIX, set(), "draft-1", scope=scope, representative_kind="live_action",
        save_profile=lambda *_args: calls.append("save") or {"ok": True},
        queue_encode=lambda *_args: calls.append("queue") or {"ok": True},
        approve_kind=lambda kind, prefix, draft: calls.append(f"kind:{kind}:{prefix}:{draft}") or {"ok": True},
    )
    if scope == "cartoon":
        assert result == {"ok": False, "code": "approval_scope_changed"}
        assert calls == []
    else:
        assert result["ok"] and result["compressing"]
        assert calls == (["save", f"kind:{scope}:{PREFIX}:draft-1", "queue"] if scope != "season" else ["save", "queue"])


@pytest.mark.parametrize("kind_code", ["source_kind_differs", "sample_changed"])
def test_a_post_save_kind_refusal_reports_the_saved_season_and_real_queue_result(kind_code: str) -> None:
    calls: list[str] = []
    result = approve_sample(
        PREFIX, set(), "draft-1", scope="live_action", representative_kind="live_action",
        save_profile=lambda *_args: calls.append("save") or {"ok": True},
        queue_encode=lambda *_args: calls.append("queue") or {"ok": False, "code": "free_space_reserve"},
        approve_kind=lambda *_args: {"ok": False, "code": kind_code},
    )
    assert result == {"ok": True, "compressing": False, "reason": "free_space_reserve", "kind_code": kind_code}
    assert calls == ["save", "queue"]


@pytest.mark.parametrize("state", ["needs_test", "waiting_for_kind", "making_test", "ready_to_compare", "waiting_for_measurement", "needs_help"])
def test_first_kind_sample_uses_existing_sample_flow_only_when_it_can_start(state: str) -> None:
    kinds = [{"kind": "live_action", "approval": None, "sample_season": None,
              "shows": [{"sample_season": PREFIX}]}]
    cards = [{"prefix": PREFIX, **_status(state, None)}]
    assert kind_sample_candidates(kinds, cards)["live_action"] == ([PREFIX] if state in {"needs_test", "waiting_for_kind"} else [])
    for settled in [{"approval": {"from_prefix": PREFIX}}, {"sample_season": PREFIX}, {"settings": [{"from_prefix": PREFIX}]}]:
        assert not kind_sample_candidates([kinds[0] | settled], cards)


def test_first_kind_sample_candidates_keep_ranked_fallbacks() -> None:
    kinds = [{"kind": kind, "approval": None, "sample_season": None,
              "shows": [{"sample_season": prefix}, {"sample_season": other}]}
             for kind, prefix, other in [("live_action", PREFIX, "tv/Other Live/Season 1"),
                                         ("cartoon", "tv/Cartoon/Season 1", "tv/Other Cartoon/Season 1")]]
    cards = [{"prefix": prefix, **_status("needs_test", "make_sample")}
             for prefix in [PREFIX, "tv/Other Live/Season 1", "tv/Cartoon/Season 1", "tv/Other Cartoon/Season 1"]]
    assert kind_sample_candidates(kinds, cards) == {"live_action": [PREFIX, "tv/Other Live/Season 1"],
                                                  "cartoon": ["tv/Cartoon/Season 1", "tv/Other Cartoon/Season 1"]}
    cards[0] = {"prefix": PREFIX, **_status("making_test", "make_sample")}
    assert kind_sample_candidates(kinds, cards)["live_action"] == ["tv/Other Live/Season 1"]


def test_sweep_leaves_a_kind_with_a_preparing_sample_alone_and_starts_the_next_kind() -> None:
    preparing = SamplePreparations()
    other_season = "tv/Other/Season 1"
    cartoon = "tv/Cartoon/Season 1"
    started: list[str] = []
    cards = [{"prefix": prefix, **_status("needs_test", "make_sample")} for prefix in (PREFIX, other_season, cartoon)]
    kinds = [{"kind": "live_action", "shows": [{"sample_season": PREFIX}, {"sample_season": other_season}]},
             {"kind": "cartoon", "shows": [{"sample_season": cartoon}]}]

    def make(folder: Mapping[str, Any], _status_payload: Mapping[str, Any]) -> dict[str, Any]:
        prefix = str(folder["prefix"])
        return preparing.run(prefix, lambda: started.append(prefix) or {"ok": True})

    def sweep() -> dict[str, Any]:
        return prepare_waiting_samples(cards, kinds, load_payloads=lambda p: ({"prefix": p}, _status("needs_test")),
                                       failed_in_a_row=lambda _prefix: 0, make=make)

    assert not preparing.run(PREFIX, sweep)
    assert started == [cartoon]


@pytest.mark.parametrize("changed", [False, True])
def test_sample_sweep_falls_back_stops_after_success_and_keeps_other_kinds_moving(changed: bool) -> None:
    prefixes = ["tv/A/Season 1", "tv/B/Season 1", "tv/C/Season 1", "tv/Cartoon/Season 1"]
    cards = [{"prefix": prefix, **_status("needs_test", "make_sample")} for prefix in prefixes]
    kinds = [{"kind": "live_action", "shows": [{"sample_season": prefix} for prefix in prefixes[:3]]},
             {"kind": "cartoon", "shows": [{"sample_season": prefixes[3]}]}]
    attempted: list[str] = []

    def fresh(prefix: str) -> tuple[dict[str, Any], dict[str, Any]]:
        key = "ready_to_make" if changed and prefix == prefixes[0] else "needs_test"
        return {"prefix": prefix}, _status(key, "make_sample")

    def make(folder: Mapping[str, Any], _status_payload: Mapping[str, Any]) -> dict[str, Any]:
        prefix = folder["prefix"]
        attempted.append(prefix)
        return {"ok": prefix != prefixes[0]}

    prepare_waiting_samples(cards, kinds, load_payloads=fresh, failed_in_a_row=lambda _prefix: 0, make=make)
    assert attempted == ([prefixes[1], prefixes[3]] if changed else [prefixes[0], prefixes[1], prefixes[3]])


@pytest.mark.parametrize("code", ["refused", "choose_size", "choose_balance"])
def test_first_sample_start_failures_retry_then_ask_and_success_or_settings_clear_the_wait(code: str) -> None:
    cards = [{"prefix": PREFIX, **_status("needs_test", "make_sample")}]
    kind = {"kind": "live_action", "shows": [{"sample_season": PREFIX}]}
    successful = False
    attempted: list[str] = []

    def fresh(prefix: str) -> tuple[dict[str, Any], dict[str, Any]]:
        return _folder(prefix=prefix), _status("needs_test", "make_sample")

    def make(folder: Mapping[str, Any], _status_payload: Mapping[str, Any]) -> dict[str, Any]:
        attempted.append(folder["prefix"])
        return {"ok": successful, "code": code}

    first = prepare_waiting_samples(cards, [kind], load_payloads=fresh, failed_in_a_row=lambda _prefix: 0, make=make)
    assert first["live_action"].prefix == PREFIX
    assert first["live_action"].reason == ("retry_backoff" if code == "refused" else code)
    second = prepare_waiting_samples(cards, [kind], load_payloads=fresh, failed_in_a_row=lambda _prefix: 0, make=make, previous=first)
    assert second["live_action"].reason == ("sample_blocked" if code == "refused" else code)
    successful = True
    assert not prepare_waiting_samples(cards, [kind], load_payloads=fresh, failed_in_a_row=lambda _prefix: 0, make=make, previous=second)
    assert len(attempted) == 3
    settled = kind | {"settings": [{"from_prefix": PREFIX}]}
    assert not prepare_waiting_samples(cards, [settled], load_payloads=fresh, failed_in_a_row=lambda _prefix: 0, make=make, previous=second)
    assert len(attempted) == 3


@pytest.mark.parametrize(("code", "missing"), [("choose_size", {"calibration": {}}), ("choose_size", {"size_goal_options": []}),
                                              ("choose_balance", {"compression_intent_options": []})])
def test_a_first_sample_choice_the_season_cannot_offer_never_asks_and_retries_like_a_refusal(code: str, missing: dict[str, Any]) -> None:
    cards = [{"prefix": PREFIX, **_status("needs_test", "make_sample")}]
    kinds = [{"kind": "live_action", "shows": [{"sample_season": PREFIX}]}]

    def nothing_to_choose(prefix: str) -> tuple[dict[str, Any], dict[str, Any]]:
        return _folder(prefix=prefix, **missing), _status("needs_test", "make_sample")

    def make(_folder_payload: Mapping[str, Any], _status_payload: Mapping[str, Any]) -> dict[str, Any]:
        return {"ok": False, "code": code}

    first = prepare_waiting_samples(cards, kinds, load_payloads=nothing_to_choose, failed_in_a_row=lambda _prefix: 0, make=make)
    second = prepare_waiting_samples(cards, kinds, load_payloads=nothing_to_choose, failed_in_a_row=lambda _prefix: 0, make=make,
                                     previous=first)
    assert (first["live_action"].reason, second["live_action"].reason) == ("retry_backoff", "sample_blocked")


@pytest.mark.parametrize(("reason", "asked"), [("choose_size", "choose_size"), ("choose_balance", "make_sample"),
                                               ("sample_blocked", "make_sample"), ("retry_backoff", None)])
def test_the_season_a_first_sample_waits_on_asks_that_question_on_its_sample_page(reason: str, asked: str | None) -> None:
    following = sample_facts(_folder(), _status("waiting_for_kind", None))
    question = with_first_sample_question(following, [SampleStartWait(PREFIX, reason)])
    assert question["action"] == asked
    if asked == "choose_size":
        assert question["size_choices"]
    assert with_first_sample_question(following, [SampleStartWait("tv/Other/Season 1", reason)]) == following
    watching = sample_facts(_folder(), _status())
    assert with_first_sample_question(watching, [SampleStartWait(PREFIX, reason)]) == watching


def test_a_first_sample_that_could_not_be_attempted_stays_quiet_across_sweeps() -> None:
    cards = [{"prefix": PREFIX, **_status("needs_test", "make_sample")}]
    kinds = [{"kind": "live_action", "shows": [{"sample_season": PREFIX}]}]
    attempted: list[str] = []

    def make(folder: Mapping[str, Any], _status_payload: Mapping[str, Any]) -> dict[str, Any]:
        attempted.append(folder["prefix"])
        return {"ok": False}

    first = prepare_waiting_samples(cards, kinds, load_payloads=lambda _prefix: None, failed_in_a_row=lambda _prefix: 0, make=make)
    second = prepare_waiting_samples(cards, kinds, load_payloads=lambda _prefix: None, failed_in_a_row=lambda _prefix: 0, make=make, previous=first)
    assert not attempted
    assert first["live_action"].reason == second["live_action"].reason == "retry_backoff"


def test_nested_movie_sample_uses_its_file_title_inside_a_season_named_folder() -> None:
    prefix = "Cinema/River/Season 2/Coast.mkv"
    facts = sample_facts(_folder(prefix=prefix, media_scope={"domain": "movie", "title": "Coast"}), {})
    assert (facts["show"], facts["season"], facts["prefix"]) == ("Coast", None, prefix)
