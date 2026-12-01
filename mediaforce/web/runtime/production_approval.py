"""Which sample approval governs a file, and the contract a production run records from it.

The rule, used by queueing, the run's saved plan, automatic publishing, manual publishing and the
folder page alike:

- The nearest folder approval governs a file. If the sampled file is gone and the folder has no
  usable size goal, the replacement can follow its approved look.
- When no folder on that path holds an approval, the title's kind may govern it. A saved sample
  at the season or movie title yields to its look if it finished before approval or before the
  current animation sort established coverage.
  Saved samples at other scopes keep their own review.
- A production run records the contract of the approval it was queued under. Queueing leaves out
  every file whose governing approval has a different contract, such as a season with its own
  sample inside a show run, so each file a run makes is governed by the approval the run recorded.
- A finished file publishes only while the approval governing it is current and its contract equals
  the one the run recorded. A changed or re-sampled approval means the file is made again.

Queueing and publishing both ask `governed_by`, so a run never records a contract that publishing
would reject for one of its files. Production actions find their approval with
`production_calibration`, so a season the page shows as following its show's approval queues
under it.

An approval governs the settings its sample tested: video, subtitles and the audio its tuning may
change. A kind's approval also says once whether 4K stays 4K; unless the Director chose to keep it, every
taller original it covers comes down to the library's tallest picture (`with_kind_picture_height`). The show's sound choice and planning, including the series lifecycle mode, stay the owner's:
the sample records them but production uses the owner's current ones (`policy_with_owner_settings`).
Changing them leaves the approval and its contract as they are, so finished files still publish.
"""

import copy
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Protocol, runtime_checkable

from sqlalchemy import select

from mediaforce.core.audio_presets import PRESET_AUDIO_KEYS, owner_sound_keys
from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import open_readonly_db
from mediaforce.core.db_tables import library_items
from mediaforce.core.evidence import stable_json_hash
from mediaforce.core.type_defs import float_value, int_value, object_dict
from mediaforce.library.content_kinds import look_group
from mediaforce.library.item_presence import LIBRARY_ITEM_PRESENT
from mediaforce.tuning.size_goals import ResolutionIntent, operator_intent_from_policy, resolution_intent_from_policy, \
    size_goal_from_policy, tallest_picture
from mediaforce.web.runtime.folder_tuning_advice import calibration_policy_hash, review_gate
from mediaforce.web.runtime.production_holds import approval_identity

LoadCalibrationState = Callable[[MediaforceConfig, str], dict[str, Any] | None]

PRODUCTION_APPROVAL_CONTRACT_SCHEMA_VERSION = 1
APPROVAL_NEEDS_FRESH_SAMPLE_CODE = "approval_needs_fresh_sample"
NEARER_APPROVAL_CODE = "nearer_approval"
_APPROVAL_FIELDS = ("accepted_at", "accepted_sample_job_id", "accepted_policy_hash")
# Saved on a kind's approval when the Director keeps 4K at 4K; absent, 4K comes down to the library's tallest picture.
KEEP_FULL_HEIGHT_FIELD = "keep_full_height"


@dataclass(frozen=True, slots=True)
class EffectiveApproval:
    """The approval governing a file, with the contract a run queued under it records."""

    prefix: str
    calibration: dict[str, Any]
    contract: dict[str, Any] | None
    # The kind of content whose approval this is, or None for a folder's own approval.
    kind: str | None = None

    @property
    def source(self) -> str:
        return "kind" if self.kind else "folder"

    @property
    def current(self) -> bool:
        """Still approved, for the sample it was approved on, with the policy unchanged since."""
        accepted_hash = str(self.calibration.get("accepted_policy_hash") or "")
        return bool(
            review_gate(self.calibration).get("can_confirm_full")
            and accepted_hash
            and accepted_hash == calibration_policy_hash(self.calibration)
        )


@runtime_checkable
class KindApprovalSource(Protocol):
    """A calibration loader that also knows the kind approval covering a TV season, when one does."""

    def __call__(self, config: MediaforceConfig, prefix: str) -> dict[str, Any] | None: ...

    def kind_approval(self, config: MediaforceConfig, rel_path: str) -> EffectiveApproval | None: ...


def _kind_approval(config: MediaforceConfig, rel_path: str, load: LoadCalibrationState) -> EffectiveApproval | None:
    return load.kind_approval(config, rel_path) if isinstance(load, KindApprovalSource) else None


@dataclass(frozen=True, slots=True)
class SampleWait:
    kind: str | None = None
    measurement_reasons: tuple[str, ...] | None = None


@runtime_checkable
class SampleWaitSource(Protocol):
    def sample_waits(self, config: MediaforceConfig) -> dict[str, SampleWait]: ...


def sample_wait(config: MediaforceConfig, prefix: str, load: LoadCalibrationState) -> SampleWait | None:
    return load.sample_waits(config).get(prefix) if isinstance(load, SampleWaitSource) else None


def offered_library_types(config: MediaforceConfig) -> dict[str, str]:
    """Library types as the kinds see them: a library not set to compress has no look, so none of its seasons or
    movies is offered, counted, sampled or queued under one. Queueing refuses such a library anyway."""
    compressing = config.source_root_map
    return {root: library_type if root in compressing else "other" for root, library_type in config.library_type_map.items()}


def season_prefix_of(config: MediaforceConfig, rel_path: str) -> str | None:
    """The TV season or movie title a kind of content covers for this path, if any (see `look_group`)."""
    return look_group(config.library_type_map, rel_path)


def sample_finished_before(job: Mapping[str, Any] | None, boundary: Any) -> bool:
    payload = object_dict(job)
    if payload.get("lane") != "sample" or payload.get("status") not in {"pending_review", "completed", "failed", "stopped", "needs_attention"}:
        return False
    try:
        finished = datetime.fromisoformat(str(payload.get("finished_at") or "").replace("Z", "+00:00"))
        cutoff = datetime.fromisoformat(str(boundary or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    return finished.tzinfo is not None and cutoff.tzinfo is not None and finished < cutoff


def sample_allows_kind(
        config: MediaforceConfig, rel_path: str, load: LoadCalibrationState, job: Mapping[str, Any] | None, boundary: Any,
) -> bool:
    saved = [prefix for prefix in approval_prefixes(rel_path) if load(config, prefix) is not None]
    return not saved or (saved == [season_prefix_of(config, rel_path)] and sample_finished_before(job, boundary))


def approval_prefixes(rel_path: str) -> list[str]:
    """The folders that could govern a file, nearest first."""
    path = PurePosixPath(str(rel_path or "").strip().strip("/"))
    if not path.parts:
        return []
    return [path.as_posix(), *(parent.as_posix() for parent in path.parents if parent.as_posix() != ".")]


def holds_approval(calibration: Mapping[str, Any] | None) -> bool:
    """True once a sample here was approved, even when the approval is old or later re-sampled."""
    return any(str(object_dict(calibration).get(field) or "").strip() for field in _APPROVAL_FIELDS)


def _has_production_size(approval: EffectiveApproval) -> bool:
    request = object_dict(object_dict(approval.contract).get("operator_intent"))
    goal = object_dict(request.get("size_goal"))
    if float_value(goal.get("value_mb")) > 0 and (
        goal.get("mode") == "absolute" or (goal.get("mode") == "normalized" and float_value(goal.get("reference_runtime_minutes")) > 0)
    ):
        return True
    video = object_dict(object_dict(approval.calibration.get("policy")).get("video"))
    size = size_goal_from_policy(video)
    return size.resolve(None).status in {"resolved", "missing_item_runtime"}


def _sampled_file_is_gone(config: MediaforceConfig, calibration: Mapping[str, Any]) -> bool:
    sample = object_dict(calibration.get("sample_item"))
    item_id = int_value(sample.get("library_item_id"))
    path = str(sample.get("rel_path") or "")
    if not (item_id > 0 or path) or not config.paths.db_path.is_file():
        return False
    identity = (library_items.c.id == item_id) | (library_items.c.rel_path == path)
    with open_readonly_db(config.paths.db_path) as connection:
        return connection.scalar(select(library_items.c.id).where(identity, LIBRARY_ITEM_PRESENT).limit(1)) is None


def effective_production_approval(
        config: MediaforceConfig,
        rel_path: str,
        load_calibration_state: LoadCalibrationState,
) -> EffectiveApproval | None:
    """The approval governing this file or folder, or None when nothing above it holds one."""
    for prefix in approval_prefixes(rel_path):
        calibration = load_calibration_state(config, prefix)
        if holds_approval(calibration):
            payload = object_dict(calibration)
            folder = EffectiveApproval(prefix, payload, production_approval_contract(payload))
            if (not _has_production_size(folder)
                    and review_gate(payload).get("can_confirm_full") and _sampled_file_is_gone(config, payload)):
                shared = _kind_approval(config, rel_path, load_calibration_state)
                if shared and shared.current and shared.contract and _has_production_size(shared):
                    return shared
            return folder
    return _kind_approval(config, rel_path, load_calibration_state)


def production_calibration(
        config: MediaforceConfig,
        prefix: str,
        load_calibration_state: LoadCalibrationState,
) -> tuple[str, dict[str, Any] | None]:
    """The saved sample a production action here runs under, and the folder it was saved at.

    A kind's approval replaces unapproved samples. Otherwise, the nearest saved sample decides,
    including a sample awaiting review. The caller's review gate judges it.
    """
    approval = effective_production_approval(config, prefix, load_calibration_state)
    if approval is not None and approval.kind is not None:
        return approval.prefix, approval.calibration
    # A whole-library scope has no folder path, so only its own saved sample can govern it.
    for candidate in approval_prefixes(prefix) or [prefix]:
        calibration = load_calibration_state(config, candidate)
        if calibration is not None:
            return candidate, calibration
    return prefix, None


def cached_calibration_loader(load_calibration_state: LoadCalibrationState) -> LoadCalibrationState:
    """Read each folder's calibration once while one action checks many files."""
    return _CachedCalibrationLoader(load_calibration_state)


ApprovedOutputBytes = Callable[[str, float | None, int], int | None]


def approved_output_bytes(approval: EffectiveApproval | None, *, runtime_seconds: float | None, source_size_bytes: int) -> int | None:
    if approval is None or not approval.current:
        return None
    video_policy = object_dict(object_dict(approval.calibration.get("policy")).get("video"))
    target_bytes = size_goal_from_policy(video_policy).resolve(runtime_seconds).target_size_bytes
    if target_bytes is None:
        return None
    kept_percent = float_value(video_policy.get("max_encoded_percent"))
    return min(target_bytes, int(source_size_bytes * kept_percent / 100)) if kept_percent > 0 else target_bytes


def approved_output_sizes(config: MediaforceConfig, load_calibration_state: LoadCalibrationState) -> ApprovedOutputBytes:
    load = cached_calibration_loader(load_calibration_state)
    approvals: dict[tuple[str, str | None], EffectiveApproval | None] = {}

    def output_bytes(rel_path: str, runtime_seconds: float | None, source_size_bytes: int) -> int | None:
        if load(config, rel_path) is not None:
            approval = effective_production_approval(config, rel_path, load)
        else:
            key = (PurePosixPath(rel_path).parent.as_posix(), season_prefix_of(config, rel_path))
            if key not in approvals:
                approvals[key] = effective_production_approval(config, rel_path, load)
            approval = approvals[key]
        return approved_output_bytes(approval, runtime_seconds=runtime_seconds, source_size_bytes=source_size_bytes)

    return output_bytes


class _CachedCalibrationLoader:
    def __init__(self, load_calibration_state: LoadCalibrationState) -> None:
        self._load = load_calibration_state
        self._cache: dict[str, dict[str, Any] | None] = {}
        self._sample_waits: dict[str, SampleWait] | None = None

    def __call__(self, config: MediaforceConfig, prefix: str) -> dict[str, Any] | None:
        if prefix not in self._cache:
            self._cache[prefix] = self._load(config, prefix)
        return self._cache[prefix]

    def kind_approval(self, config: MediaforceConfig, rel_path: str) -> EffectiveApproval | None:
        return _kind_approval(config, rel_path, self._load)

    def sample_waits(self, config: MediaforceConfig) -> dict[str, SampleWait]:
        waits = self._sample_waits
        if waits is None:
            waits = self._load.sample_waits(config) if isinstance(self._load, SampleWaitSource) else {}
            self._sample_waits = waits
        return waits


def production_approval_contract(calibration: Mapping[str, Any]) -> dict[str, Any] | None:
    """What a production run records about its approval; None for an approval too old to say."""
    sample_job_id = str(calibration.get("accepted_sample_job_id") or "").strip()
    policy_hash = str(calibration.get("accepted_policy_hash") or "").strip()
    sample_item = object_dict(calibration.get("sample_item"))
    operator_intent = object_dict(sample_item.get("resolved_operator_intent"))
    request = object_dict(operator_intent.get("request"))
    if not request:
        policy = object_dict(calibration.get("policy"))
        intent = operator_intent_from_policy(
            object_dict(policy.get("video")),
            audio_policy=object_dict(policy.get("audio")),
            subtitle_policy=object_dict(policy.get("subtitle")),
        )
        if intent.requires_confirmation:
            return None
        request = intent.request_payload()
    if not sample_job_id or not policy_hash or not request:
        return None
    # A show's sound choice is part of what the owner asked for, so a new choice counts as a changed request.
    audio_preset = str(object_dict(object_dict(calibration.get("policy")).get("audio")).get("preset") or "")
    if audio_preset:
        request = {**request, "audio_preset": audio_preset}
    # Choosing to keep 4K changes what the files it covers look like, so files made before the choice are made again.
    if calibration.get(KEEP_FULL_HEIGHT_FIELD):
        request = {**request, KEEP_FULL_HEIGHT_FIELD: True}
    return {
        "schema_version": PRODUCTION_APPROVAL_CONTRACT_SCHEMA_VERSION,
        "sample_job_id": sample_job_id,
        "policy_hash": policy_hash,
        "operator_intent_hash": f"sha256:{stable_json_hash(request)}",
        "operator_intent": request,
    }


def valid_production_approval_contract(payload: Mapping[str, Any] | None) -> dict[str, Any] | None:
    contract = object_dict(payload)
    request = object_dict(contract.get("operator_intent"))
    if (
            int_value(contract.get("schema_version")) != PRODUCTION_APPROVAL_CONTRACT_SCHEMA_VERSION
            or not str(contract.get("sample_job_id") or "").strip()
            or not str(contract.get("policy_hash") or "").strip()
            or not request
    ):
        return None
    expected_hash = f"sha256:{stable_json_hash(request)}"
    if str(contract.get("operator_intent_hash") or "").strip() != expected_hash:
        return None
    return contract


def governed_by(approval: EffectiveApproval | None, contract: Mapping[str, Any] | None) -> bool:
    """True when the approval governing a file is the one that recorded this contract."""
    return approval is not None and approval.contract is not None and approval.contract == contract


def production_approval_matches(
        approval: EffectiveApproval | None,
        manifest: Mapping[str, Any],
        item: Mapping[str, Any],
) -> bool:
    """True when the approval governing the file now is the one its run was queued under.

    A run saved before runs recorded their approval matches only when the file's policy is the
    approved one.
    """
    if approval is None or not approval.current:
        return False
    recorded = object_dict(manifest.get("selection")).get("production_approval_contract")
    if recorded:
        return governed_by(approval, valid_production_approval_contract(object_dict(recorded)))
    policy = object_dict(item.get("resolved_policy"))
    accepted_hash = str(approval.calibration.get("accepted_policy_hash") or "")
    return bool(policy) and calibration_policy_hash({"policy": policy}) == accepted_hash


def superseded_by_kind(approval: EffectiveApproval | None, manifest: Mapping[str, Any]) -> bool:
    """True when a kind's current approval governs a file whose run recorded a different approval.

    Such a file is made again under the current approval, never published under the one it was made with: the
    kind's 4K choice changed, or its approval was replaced (such as bright live action merging into live action).
    """
    recorded = valid_production_approval_contract(object_dict(object_dict(manifest.get("selection")).get(
        "production_approval_contract")))
    return (approval is not None and approval.kind is not None and approval.current and approval.contract is not None
            and recorded is not None and recorded != approval.contract)


def approved_production_policy(config: MediaforceConfig, prefix: str, calibration: Mapping[str, Any]) -> dict[str, Any]:
    return with_kind_picture_height(policy_with_owner_settings(object_dict(calibration.get("policy")), config, prefix), calibration, config)


def policy_with_owner_settings(
        sample_policy: Mapping[str, Any],
        config: MediaforceConfig,
        prefix: str,
) -> dict[str, Any]:
    """The part of an approved sample's policy that the sample owns, to apply over this folder's settings.

    Planning and the sound-choice audio keys are left out. Applied as the folder's top override, the
    owner's current sound and lifecycle still come through from the folder, show and library below
    it; saved, it leaves the folder's own sound and planning as they were and inherits the rest.
    """
    sample_audio = object_dict(sample_policy.get("audio"))
    # Under a sound choice every preset key is the owner's, even where the sample saw none.
    owner_keys = owner_sound_keys(sample_audio) | (
        frozenset(PRESET_AUDIO_KEYS) if config.has_sound_choice(prefix) else frozenset()
    )
    audio = {key: value for key, value in sample_audio.items() if key not in owner_keys}
    policy = {section: values for section, values in sample_policy.items() if section not in {"planning", "audio"}}
    if audio:
        policy["audio"] = audio
    return copy.deepcopy(policy)


def sample_kept_full_height(calibration: Mapping[str, Any], config: MediaforceConfig) -> bool:
    """Whether an approved sample was made from an original taller than the library's tallest picture and kept it.

    A kind approved from such a sample keeps 4K, so the look, the sample's own folder and production agree.
    """
    limit = tallest_picture(object_dict(config.raw.get("video")))
    height = int_value(object_dict(calibration.get("sample_item")).get("height"))
    if limit <= 0 or height <= limit:
        return False
    resolution = resolution_intent_from_policy(object_dict(object_dict(calibration.get("policy")).get("video")))
    return resolution.mode == "source" or (resolution.mode == "max_height" and (resolution.max_height or 0) >= height)


def with_kind_picture_height(policy: Mapping[str, Any], calibration: Mapping[str, Any], config: MediaforceConfig) -> dict[str, Any]:
    """The production policy under a kind's approval, with the kind's 4K choice applied.

    A kind's approval was sampled on one show, so its own height setting never decides another show's 4K: 4K comes
    down to the library's tallest picture unless the Director chose to keep it. A lower limit the sample chose stays.
    A folder's own approval is returned as it is; its sample already made the choice for that folder.
    """
    limit = tallest_picture(object_dict(config.raw.get("video")))
    if not calibration.get("kind_approved_at") or limit <= 0:
        return dict(policy)
    video = object_dict(policy.get("video"))
    resolution = resolution_intent_from_policy(video)
    cap = (resolution.max_height or 0) if resolution.mode == "max_height" else 0
    if calibration.get(KEEP_FULL_HEIGHT_FIELD):
        cap = 0 if cap >= limit else cap
    elif cap <= 0 or cap > limit:
        cap = limit
    chosen = ResolutionIntent("max_height", cap, "kind_approval") if cap > 0 else ResolutionIntent("source", None, "kind_approval")
    return {**policy, "video": {**video, **chosen.policy_fragment()["video"]}}


def production_approval_identity(calibration: Mapping[str, Any]) -> str:
    """The approval a production run is queued under, as recorded on the files it holds back."""
    payload = object_dict(calibration)
    return approval_identity(payload, production_approval_contract(payload))


def approval_needs_fresh_sample_response() -> dict[str, Any]:
    return {
        "ok": False,
        "code": APPROVAL_NEEDS_FRESH_SAMPLE_CODE,
        "message": (
            "This approval was saved by an older version of Mediaforce and does not record what was "
            "approved, so nothing was queued. Make a fresh sample here and approve it, then start again."
        ),
    }


def nearer_approval_reason(approval: EffectiveApproval, rel_path: str) -> str:
    """Why a run leaves out a file that a nearer approval governs."""
    if approval.prefix == str(rel_path or "").strip().strip("/"):
        return "It has its own approved settings. Start it on its own."
    name = PurePosixPath(approval.prefix).name
    return f"{name} has its own approved settings. Start {name} on its own."
