import errno
import json
import logging
import os
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy import update
from sqlalchemy.exc import OperationalError

from mediaforce.core.media_storage import probe_media_path
from mediaforce.core.binaries import ffmpeg_binary
from mediaforce.core.binaries import ffprobe_binary
from mediaforce.library.season_redo import finish_redo_file, verify_redo_input
from mediaforce.core.config import MediaforceConfig
from mediaforce.core.db import DBClient, DBRow
from mediaforce.core.db_tables import encode_jobs
from mediaforce.core.db_tables import library_items
from mediaforce.core.db_tables import staged_artifacts
from mediaforce.core.db_tables import season_redos, source_moves, source_transitions
from mediaforce.core.process_control import run_command
from mediaforce.core.type_defs import float_value
from mediaforce.core.type_defs import int_value
from mediaforce.core.type_defs import object_dict
from mediaforce.core.type_defs import object_list
from mediaforce.core.utils import content_version_fingerprint
from mediaforce.encoding.free_space import ReservePreflight, promotion_reserve_preflight
from mediaforce.encoding.source_publication import apply_source_moves, commit_source_publish, \
    prepare_source_publish, reconcile_source_publish
from mediaforce.library.media_scopes import logical_library_rel_path, scope_descendant_filter
from mediaforce.library.motion_keep_state import library_item_ids_kept_original
from mediaforce.library.source_evidence import observe_file
from mediaforce.tuning.compression_intent import compression_intent_from_item
from mediaforce.tuning.production_lineage import validated_target_identity
from mediaforce.tuning.production_outcomes import append_target_production_outcome, prepare_target_production_outcome
from mediaforce.tuning.stream_budget import item_output_size_goal

LOGGER = logging.getLogger(__name__)

TRANSIENT_FILE_BUSY_ERRNOS = {errno.EBUSY}
TRANSIENT_FILE_BUSY_RETRY_ATTEMPTS = 8
TRANSIENT_FILE_BUSY_RETRY_DELAY_SECONDS = 0.25
PACKET_DURATION_STREAM_SELECTORS = ("v:0", "a:0")
# Observed header-only stream outputs were 1,116 and 1,369 bytes (#620); no real encode is this small.
HEADER_ONLY_OUTPUT_MAX_BYTES = 64 * 1024
# A mounted share can trail the encode host's rename by a few seconds (#906): look again before asking the host.
UNSEEN_OUTPUT_LOCAL_RECHECK_DELAYS_SECONDS = (0.5, 1.0, 2.0)
# Once the encode host shows the file, give this machine's view of the share a little longer to catch up.
UNSEEN_OUTPUT_HOST_CONFIRMED_DELAYS_SECONDS = (2.0, 4.0, 8.0)
ENCODER_LOG_TAIL_MAX_CHARS = 2000


class UnreadableEncodeOutputError(RuntimeError):
    """The encoder reported success but its staged output cannot be probed."""


class StagedOutputHeldForReviewError(RuntimeError):
    """A finished output that could not be probed is kept on disk because it may be repairable."""


class FinishedOutputNotVisibleError(RuntimeError):
    """The encode host finished its output, but this machine's view of the shared storage does not show it."""

    def __init__(self, message: str, *, encoder_log_tail: str = "") -> None:
        super().__init__(message)
        self.encoder_log_tail = encoder_log_tail


class PromotionWaiting(RuntimeError):
    """A temporary condition holds this file back; nothing moved and it can be published later."""

    def __init__(self, message: str, *, reason_code: str | None = None) -> None:
        super().__init__(message)
        self.reason_code = reason_code


class PromotionRestoreError(RuntimeError):
    """A failed promotion could not put its files back, so an original may be out of place."""


class UnverifiedStagedCopy(ValueError):
    pass


# A finished file below this share of the size its sample predicted waits for the owner instead of being
# published (owner decision on #633: 70%). Across 516 production encodes, one file fell below it.
FAR_BELOW_PREDICTION_RATIO = 0.70
FINAL_SIZE_GOAL_CHECK = "staged file satisfies the approved final size contract"
FAR_BELOW_PREDICTION_CHECK = "staged file is not far smaller than its sample predicted"
PUBLISH_COPY_UNVERIFIED = "copy_unverified"
UNVERIFIED_COPY_REASON = "Mediaforce couldn’t confirm this is the copy it made. Make it again to replace the original."


def staged_copy_requires_remake(validation: Mapping[str, Any]) -> bool:
    return object_dict(validation.get("automatic_publish")).get("state") == PUBLISH_COPY_UNVERIFIED


def _assert_staged_copy_identity(connection: DBClient, row: DBRow, *, checking: bool = False) -> bool:
    from mediaforce.library.staged_integrity import reconcile_staged_copy, stage_stat_matches

    validation = _stored_validation(row)
    if staged_copy_requires_remake(validation):
        raise UnverifiedStagedCopy(UNVERIFIED_COPY_REASON)
    prepared = bool(validation.get("prepared_container_repair"))
    if not checking and prepared:
        raise PromotionWaiting("The repaired copy still needs to be checked before publishing.")
    if prepared and reconcile_staged_copy(connection, row):
        return True
    if stage_stat_matches(row, Path(row["staging_path"]).stat()):
        return False
    if prepared or not reconcile_staged_copy(connection, row):
        raise UnverifiedStagedCopy(UNVERIFIED_COPY_REASON)
    return True


def _retry_transient_file_busy(operation: Callable[[], Any]) -> Any:
    for attempt in range(TRANSIENT_FILE_BUSY_RETRY_ATTEMPTS):
        try:
            return operation()
        except OSError as exc:
            if exc.errno not in TRANSIENT_FILE_BUSY_ERRNOS or attempt == TRANSIENT_FILE_BUSY_RETRY_ATTEMPTS - 1:
                raise
            time.sleep(TRANSIENT_FILE_BUSY_RETRY_DELAY_SECONDS)
    return None


def safe_unlink(path: Path) -> None:
    def _unlink() -> None:
        path.unlink(missing_ok=True)

    _retry_transient_file_busy(_unlink)


def partial_output_path(staging_path: Path) -> Path:
    return staging_path.with_name(f"{staging_path.stem}.partial{staging_path.suffix}")


def finalize_output_path(
        temp_output: Path,
        staging_path: Path,
        *,
        host_output_sizes: Callable[[Sequence[Path]], dict[Path, int]] | None = None,
        host_label: str = "",
        encoder_stderr: str = "",
) -> None:
    """Move the finished output into place, or explain why it is not where the encoder put it.

    ``host_output_sizes`` reads the files the encode host itself sees; it is given only when the host
    wrote the output to storage this machine mounts too, whose view of it can lag the host's.
    """
    if _finalize_visible_output(temp_output, staging_path):
        return
    log_tail = (encoder_stderr or "").strip()[-ENCODER_LOG_TAIL_MAX_CHARS:]
    missing = f"Encoded output missing after ffmpeg completed: {temp_output}"
    if host_output_sizes is None:
        raise FileNotFoundError(_with_encoder_log_tail(missing, log_tail))
    if _finalize_after_waits(temp_output, staging_path, UNSEEN_OUTPUT_LOCAL_RECHECK_DELAYS_SECONDS):
        return
    host_name = host_label or "that ran it"
    try:
        host_sizes: dict[Path, int] | None = host_output_sizes((staging_path, temp_output))
        host_error = ""
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        host_sizes = None
        host_error = str(exc).strip() or type(exc).__name__
    if host_sizes is not None and not host_sizes:
        raise FileNotFoundError(
            _with_encoder_log_tail(f"{missing}. The encode host {host_name} does not have it either.", log_tail)
        )
    if _finalize_after_waits(temp_output, staging_path, UNSEEN_OUTPUT_HOST_CONFIRMED_DELAYS_SECONDS):
        return
    if host_sizes:
        host_path, host_size = next(iter(host_sizes.items()))
        message = (
            f"The encode host {host_name} has the finished file but this machine cannot see it: "
            f"{host_path} ({host_size} bytes there)."
        )
    else:
        message = (
            f"The encode host {host_name} reported the finished file but this machine cannot see it, "
            f"and the host could not be asked ({host_error}): {staging_path}."
        )
    message = f"{message} It will be encoded again."
    LOGGER.warning("%s Encoder log tail:\n%s", message, log_tail)
    raise FinishedOutputNotVisibleError(message, encoder_log_tail=log_tail)


def _finalize_visible_output(temp_output: Path, staging_path: Path) -> bool:
    def _finalize() -> bool:
        if probe_media_path(temp_output).exists_or_raise():
            temp_output.replace(staging_path)
            return True
        return probe_media_path(staging_path).exists_or_raise()

    return bool(_retry_transient_file_busy(_finalize))


def _finalize_after_waits(temp_output: Path, staging_path: Path, delays: Sequence[float]) -> bool:
    for delay in delays:
        time.sleep(delay)
        # Listing the folder makes an SMB client read it again instead of answering from its cache.
        try:
            os.listdir(staging_path.parent)
        except OSError:
            pass
        if _finalize_visible_output(temp_output, staging_path):
            return True
    return False


def _with_encoder_log_tail(message: str, log_tail: str) -> str:
    return f"{message}\nEncoder log tail:\n{log_tail}" if log_tail else message


def probe_packet_end_seconds(path: Path, stream_selector: str) -> float | None:
    result = run_command(
        [
            ffprobe_binary(),
            "-v",
            "error",
            "-select_streams",
            stream_selector,
            "-show_packets",
            "-show_entries",
            "packet=pts_time,dts_time,duration_time",
            "-of",
            "csv=p=0",
            str(path),
        ]
    )
    if result.returncode != 0:
        return None
    max_end: float | None = None
    for line in result.stdout.splitlines():
        values = [_float_or_none(part) for part in line.split(",")]
        timestamp = next((value for value in values[:2] if value is not None), None)
        if timestamp is None:
            continue
        duration = values[2] if len(values) > 2 and values[2] is not None else 0.0
        packet_end = timestamp + max(duration, 0.0)
        max_end = packet_end if max_end is None else max(max_end, packet_end)
    return max_end


def remux_container_metadata(staging_path: Path, repaired_path: Path) -> None:
    safe_unlink(repaired_path)
    result = run_command(
        [
            ffmpeg_binary(),
            "-v",
            "error",
            "-y",
            "-i",
            str(staging_path),
            "-map",
            "0",
            "-c",
            "copy",
            str(repaired_path),
        ]
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "ffmpeg remux failed").strip()
        raise RuntimeError(detail)


def _float_or_none(value: str) -> float | None:
    value = value.strip()
    if not value or value == "N/A":
        return None
    try:
        return float(value)
    except ValueError:
        return None


def staged_size_prediction(stored_validation: dict[str, Any], staged_size_bytes: int) -> dict[str, Any] | None:
    """How the finished file compares with the size its selected sample predicted, or None without one.

    The prediction comes from the encode's target-size trace, the calibrated one after a final-size retry,
    and is carried forward on every later check along with the owner's decision to keep the file.
    """
    carried = object_dict(stored_validation.get("size_prediction"))
    predicted_bytes = int_value(carried.get("predicted_bytes"))
    source = str(carried.get("source") or "")
    if predicted_bytes <= 0:
        selected = object_dict(object_dict(stored_validation.get("target_size_trace")).get("selected_candidate"))
        calibrated_bytes = int_value(selected.get("calibrated_predicted_whole_episode_bytes"))
        predicted_bytes = calibrated_bytes or int_value(selected.get("predicted_whole_episode_bytes"))
        source = "calibrated" if calibrated_bytes > 0 else "sample"
    if predicted_bytes <= 0 or staged_size_bytes <= 0:
        return None
    ratio = staged_size_bytes / predicted_bytes
    owner_kept_at = str(carried.get("owner_kept_at") or "") or None
    return {
        "predicted_bytes": predicted_bytes,
        "source": source,
        "actual_bytes": staged_size_bytes,
        "ratio": round(ratio, 4),
        "threshold": FAR_BELOW_PREDICTION_RATIO,
        "owner_kept_at": owner_kept_at,
        "held": ratio < FAR_BELOW_PREDICTION_RATIO and owner_kept_at is None,
    }


def encoder_final_size_miss(stored_validation: dict[str, Any]) -> dict[str, Any] | None:
    """The encoder's own record that the finished copy missed its final size band, or None."""
    verification = object_dict(stored_validation.get("target_size_verification"))
    if verification.get("passed") is False and verification.get("status") in {"over_target", "under_target"}:
        return verification
    return None


def _stored_validation(row: Any) -> dict[str, Any]:
    try:
        return object_dict(json.loads(str(row.get("validation_json") or "{}")))
    except json.JSONDecodeError:
        return {}


def validate_one_item(
        connection: DBClient,
        config: MediaforceConfig,
        item: dict[str, Any],
        *,
        probe_media: Callable[[Path], Any],
        source_has_preservable_subtitles: Callable[[list[dict[str, Any]]], bool],
        check: Callable[[dict[str, Any], bool, str], None],
        timestamp: Callable[[], str],
        record_event: Callable[[DBClient, int, str, dict[str, Any]], None],
        packet_end_probe: Callable[[Path, str], float | None],
        remux_container: Callable[[Path, Path], None],
) -> dict[str, Any]:
    stage_query = select(staged_artifacts).where(staged_artifacts.c.library_item_id == item["library_item_id"])
    row = connection.execute(stage_query).mappings().fetchone()
    if row is None:
        raise FileNotFoundError(f"No staged artifact found for item {item['library_item_id']}")

    if row.get("promoted_at") is not None:
        return json.loads(row["validation_json"] or "{}")
    if _assert_staged_copy_identity(connection, row, checking=True):
        connection.commit()
        row = connection.execute(stage_query).mappings().one()
    staging_path = Path(row["staging_path"])
    staged_probe = probe_media(staging_path)
    staged_size_bytes = staging_path.stat().st_size
    source_size_bytes = int(item["source_size_bytes"])
    validation = {
        "passed": True,
        "checks": [],
        "source_size_bytes": source_size_bytes,
        "staged_size_bytes": staged_size_bytes,
        "bytes_saved": source_size_bytes - staged_size_bytes,
        "size_ratio": round(staged_size_bytes / source_size_bytes, 4) if source_size_bytes else None,
    }

    source_has_english_subs = source_has_preservable_subtitles(object_list(item.get("subtitle_summary")))
    require_size_reduction = bool(config.validation.get("require_size_reduction", True))
    source_duration_seconds = float_value(item.get("duration_seconds") or row.get("source_duration_seconds"))
    staged_duration_seconds = float_value(staged_probe.duration_seconds)
    repair_candidate_path: Path | None = None
    installed_repair_stat: os.stat_result | None = None
    if source_duration_seconds > 0:
        repair = _maybe_repair_unreadable_container_duration(
            item,
            staging_path,
            staged_probe,
            staged_size_bytes=staged_size_bytes,
            source_size_bytes=source_size_bytes,
            source_duration_seconds=source_duration_seconds,
            require_size_reduction=require_size_reduction,
            source_has_english_subs=source_has_english_subs,
            source_has_preservable_subtitles=source_has_preservable_subtitles,
            probe_media=probe_media,
            packet_end_probe=packet_end_probe,
            remux_container=remux_container,
        )
        if repair:
            candidate_path_value = repair.pop("_candidate_path", None)
            validation["container_metadata_repair"] = repair
            if candidate_path_value:
                repair_candidate_path = Path(str(candidate_path_value))
                staged_probe = probe_media(repair_candidate_path)
                staged_size_bytes = repair_candidate_path.stat().st_size
                validation.update(
                    {
                        "staged_size_bytes": staged_size_bytes,
                        "bytes_saved": source_size_bytes - staged_size_bytes,
                        "size_ratio": round(staged_size_bytes / source_size_bytes, 4) if source_size_bytes else None,
                    }
                )
                staged_duration_seconds = float_value(staged_probe.duration_seconds)

    check(validation, staged_probe.video_codec == "av1", "video codec is AV1")
    check(validation, staged_probe.audio_track_count == 1, "exactly one audio track remains")
    check(validation, staged_probe.english_audio_count == staged_probe.audio_track_count, "all audio tracks are tagged English")

    if source_has_english_subs:
        check(validation, staged_probe.english_subtitle_count >= 1, "English subtitles were preserved")
        if staged_probe.english_subtitle_count:
            subtitles = json.loads(staged_probe.subtitle_summary_json)
            first_language = subtitles[0].get("language") if subtitles else None
            first_default = subtitles[0].get("default") if subtitles else 0
            first_forced = subtitles[0].get("forced") if subtitles else 0
            check(validation, first_language == "eng", "first subtitle is English")
            if any(not subtitle.get("forced") for subtitle in subtitles):
                check(validation, first_default == 1, "first subtitle is default")
            else:
                check(validation, first_forced == 1, "forced-only subtitle outputs stay flagged forced")

    if require_size_reduction:
        check(validation, staged_size_bytes < source_size_bytes, "staged file is smaller than source")

    resolved_size_goal = item_output_size_goal(item)
    final_lower_bound_bytes = int_value(resolved_size_goal.get("final_lower_bound_bytes"))
    final_upper_bound_bytes = int_value(resolved_size_goal.get("final_upper_bound_bytes"))
    # The encoder's size miss is the size result and is carried on every later check; only the owner's keep clears it.
    encoder_size_miss = encoder_final_size_miss(_stored_validation(row))
    if encoder_size_miss is not None:
        validation["target_size_verification"] = encoder_size_miss
    # The owner's keep covers only the exact copy they saw; a remade file must meet its goal again.
    kept = object_dict(_stored_validation(row).get("final_size_goal"))
    owner_kept = bool(kept.get("owner_kept_at")) and int_value(kept.get("owner_kept_bytes")) == staged_size_bytes
    if final_lower_bound_bytes > 0 and final_upper_bound_bytes >= final_lower_bound_bytes:
        compression_intent = compression_intent_from_item(item)
        quality_score = float_value(row.get("quality_score"))
        quality_target = float_value(row.get("quality_target"))
        quality_target_met = quality_score > 0 and quality_target > 0 and quality_score >= quality_target
        # A size goal is a budget: coming in under it is fine once measured quality met its target.
        accepted_under_target = staged_size_bytes < final_lower_bound_bytes and (
            compression_intent.accepts_under_target_result
            or (
                not compression_intent.requires_confirmation
                and compression_intent.level == "balanced"
                and quality_target_met
            )
        )
        validation["final_size_goal"] = {
            "target_size_bytes": int_value(resolved_size_goal.get("target_size_bytes")) or None,
            "lower_bound_bytes": final_lower_bound_bytes,
            "upper_bound_bytes": final_upper_bound_bytes,
            "tolerance_percent": float_value(resolved_size_goal.get("final_output_tolerance_percent")) or None,
            "accepted_under_target": accepted_under_target,
            "quality_target_met": quality_target_met,
            **({"owner_kept_at": kept["owner_kept_at"], "owner_kept_bytes": staged_size_bytes} if owner_kept else {}),
        }
        check(
            validation,
            owner_kept or (
                encoder_size_miss is None
                and (accepted_under_target or final_lower_bound_bytes <= staged_size_bytes <= final_upper_bound_bytes)
            ),
            FINAL_SIZE_GOAL_CHECK,
        )
    elif encoder_size_miss is not None:
        # Without a band to measure against, only the owner's keep of this exact copy clears the encoder's miss.
        validation["final_size_goal"] = {
            "target_size_bytes": int_value(encoder_size_miss.get("target_size_bytes")) or None,
            "lower_bound_bytes": int_value(encoder_size_miss.get("lower_bound_bytes")) or None,
            "upper_bound_bytes": int_value(encoder_size_miss.get("upper_bound_bytes")) or None,
            "tolerance_percent": float_value(encoder_size_miss.get("tolerance_percent")) or None,
            "accepted_under_target": False,
            **({"owner_kept_at": kept["owner_kept_at"], "owner_kept_bytes": staged_size_bytes} if owner_kept else {}),
        }
        check(validation, owner_kept, FINAL_SIZE_GOAL_CHECK)

    size_prediction = staged_size_prediction(_stored_validation(row), staged_size_bytes)
    if size_prediction is not None:
        validation["size_prediction"] = size_prediction
        check(validation, not size_prediction["held"], FAR_BELOW_PREDICTION_CHECK)

    if source_duration_seconds > 0:
        check(validation, staged_duration_seconds > 0, "staged file duration is readable")
        if staged_duration_seconds > 0:
            minimum_expected_duration = _minimum_expected_duration(source_duration_seconds)
            check(
                validation,
                staged_duration_seconds >= minimum_expected_duration,
                "staged duration closely matches the source",
            )

    if repair_candidate_path is not None:
        repair_payload = validation.get("container_metadata_repair")
        if validation["passed"]:
            if not isinstance(repair_payload, dict):
                raise RuntimeError("The container repair is missing its validation results")
            prepared = observe_file(repair_candidate_path, full_digest=True)
            saved = _stored_validation(row)
            saved["prepared_container_repair"] = {
                **repair_payload, "sha256": prepared["sha256"], "size_bytes": prepared["size_bytes"],
            }
            connection.execute(
                update(staged_artifacts)
                .where(staged_artifacts.c.library_item_id == item["library_item_id"])
                .values(validation_json=json.dumps(saved, separators=(",", ":")))
            )
            connection.commit()
            repair_candidate_path.replace(staging_path)
            installed_repair_stat = staging_path.stat()
            repair_payload["repaired"] = True
            repair_payload["sha256"] = prepared["sha256"]
        else:
            if isinstance(repair_payload, dict):
                repair_payload["skipped_reason"] = "normal validation failed after remux candidate"
            safe_unlink(repair_candidate_path)

    if "container_metadata_repair" not in validation:
        prior_repair_payload = object_dict(_stored_validation(row).get("container_metadata_repair"))
        if prior_repair_payload.get("sha256"):
            validation["container_metadata_repair"] = prior_repair_payload

    if validation["passed"] and row.get("target_lineage_json"):
        validation["target_lineage_identity"] = validated_target_identity(row, item, staging_path)
    now = timestamp()
    # The repair replaces the staged file, so the recorded stat must follow it or the
    # integrity report sees drift. staging_fingerprint stays bound to the original encode.
    repaired_stat_values = (
        {
            "staging_size_bytes": installed_repair_stat.st_size,
            "staging_mtime_ns": installed_repair_stat.st_mtime_ns,
        }
        if installed_repair_stat is not None
        else {}
    )
    connection.execute(
        update(staged_artifacts)
        .where(staged_artifacts.c.library_item_id == item["library_item_id"])
        .values(
            validation_json=json.dumps(validation, separators=(",", ":")),
            validated_at=now,
            updated_at=now,
            **repaired_stat_values,
        )
    )
    if validation["passed"]:
        connection.execute(
            update(library_items)
            .where(library_items.c.id == item["library_item_id"])
            .values(status="validated", updated_at=now)
        )
    record_event(connection, item["library_item_id"], "validation_completed", validation)
    connection.commit()
    return validation


def _maybe_repair_unreadable_container_duration(
        item: dict[str, Any],
        staging_path: Path,
        staged_probe: Any,
        *,
        staged_size_bytes: int,
        source_size_bytes: int,
        source_duration_seconds: float,
        require_size_reduction: bool,
        source_has_english_subs: bool,
        source_has_preservable_subtitles: Callable[[list[dict[str, Any]]], bool],
        probe_media: Callable[[Path], Any],
        packet_end_probe: Callable[[Path, str], float | None],
        remux_container: Callable[[Path, Path], None],
) -> dict[str, Any] | None:
    if float_value(staged_probe.duration_seconds) > 0:
        return None

    repair = {
        "attempted": False,
        "repaired": False,
        "reason": "staged duration was unreadable",
    }
    if not _non_duration_checks_allow_container_repair(
            item,
            staged_probe,
            staged_size_bytes=staged_size_bytes,
            source_size_bytes=source_size_bytes,
            require_size_reduction=require_size_reduction,
            source_has_english_subs=source_has_english_subs,
            source_has_preservable_subtitles=source_has_preservable_subtitles,
    ):
        repair["skipped_reason"] = "another validation check failed"
        return repair

    source_path_value = item.get("source_path")
    if not source_path_value:
        repair["skipped_reason"] = "source path missing"
        return repair
    try:
        source_probe = probe_media(Path(str(source_path_value)))
    except Exception as exc:  # noqa: BLE001 - validation should fail closed on probe issues.
        repair["skipped_reason"] = f"source duration probe failed: {exc}"
        return repair
    probed_source_duration = float_value(source_probe.duration_seconds)
    if probed_source_duration <= 0:
        repair["skipped_reason"] = "source duration unreadable"
        return repair

    repair["source_duration_seconds"] = round(probed_source_duration, 3)
    effective_source_duration = probed_source_duration or source_duration_seconds
    try:
        packet_endpoints = _packet_endpoints(staging_path, packet_end_probe)
    except Exception as exc:  # noqa: BLE001 - optional repair must not mask the validation failure.
        repair["skipped_reason"] = f"packet timestamp probe failed: {exc}"
        return repair
    repair["packet_end_seconds"] = {
        selector: round(endpoint, 3) if endpoint is not None else None
        for selector, endpoint in packet_endpoints.items()
    }
    if not _packet_endpoints_reach_duration(packet_endpoints, effective_source_duration):
        repair["skipped_reason"] = "packet timestamps did not prove the staged file is complete"
        return repair

    repaired_path = staging_path.with_name(f"{staging_path.stem}.remuxing{staging_path.suffix}")
    repair["attempted"] = True
    try:
        remux_container(staging_path, repaired_path)
        repaired_probe = probe_media(repaired_path)
        repaired_duration_seconds = float_value(repaired_probe.duration_seconds)
        repair["repaired_duration_seconds"] = round(repaired_duration_seconds, 3)
        if repaired_duration_seconds < _minimum_expected_duration(effective_source_duration):
            repair["skipped_reason"] = "remuxed duration still did not match source"
            return repair
        repair["_candidate_path"] = str(repaired_path)
    except Exception as exc:  # noqa: BLE001 - validation should retain original staged file on repair issues.
        repair["error"] = str(exc)
        return repair
    finally:
        if "_candidate_path" not in repair:
            safe_unlink(repaired_path)

    return repair


def _non_duration_checks_allow_container_repair(
        item: dict[str, Any],
        staged_probe: Any,
        *,
        staged_size_bytes: int,
        source_size_bytes: int,
        require_size_reduction: bool,
        source_has_english_subs: bool,
        source_has_preservable_subtitles: Callable[[list[dict[str, Any]]], bool],
) -> bool:
    if staged_probe.video_codec != "av1":
        return False
    if staged_probe.audio_track_count != 1:
        return False
    if staged_probe.english_audio_count != staged_probe.audio_track_count:
        return False
    if require_size_reduction and staged_size_bytes >= source_size_bytes:
        return False
    if source_has_english_subs:
        if staged_probe.english_subtitle_count < 1:
            return False
        subtitles = json.loads(staged_probe.subtitle_summary_json)
        first_language = subtitles[0].get("language") if subtitles else None
        first_default = subtitles[0].get("default") if subtitles else 0
        first_forced = subtitles[0].get("forced") if subtitles else 0
        if first_language != "eng":
            return False
        if any(not subtitle.get("forced") for subtitle in subtitles):
            return first_default == 1
        return first_forced == 1
    return not source_has_preservable_subtitles(object_list(item.get("subtitle_summary")))


def _packet_endpoints(staging_path: Path, packet_end_probe: Callable[[Path, str], float | None]) -> dict[str, float | None]:
    return {
        selector: packet_end_probe(staging_path, selector)
        for selector in PACKET_DURATION_STREAM_SELECTORS
    }


def _packet_endpoints_reach_duration(packet_endpoints: dict[str, float | None], source_duration_seconds: float) -> bool:
    minimum_expected_duration = _minimum_expected_duration(source_duration_seconds)
    video_end = packet_endpoints.get("v:0")
    audio_end = packet_endpoints.get("a:0")
    if video_end is None or video_end < minimum_expected_duration:
        return False
    return audio_end is not None and audio_end >= minimum_expected_duration


def _minimum_expected_duration(source_duration_seconds: float) -> float:
    return max(source_duration_seconds * 0.98, source_duration_seconds - 2.0)


def _archive_backup_path(archive_path: Path) -> Path:
    return archive_path.with_name(f".{archive_path.name}.promotion-backup-{uuid4().hex}")


def recover_pending_delivery(connection: DBClient, config: MediaforceConfig, item_id: int) -> None:
    pending = list(connection.execute(select(source_transitions.c.operation_id).where(
        source_transitions.c.library_item_id == item_id,
        source_transitions.c.outcome.in_(("prepared", "unresolved")),
    )).scalars())
    for operation in pending:
        if not reconcile_source_publish(connection, operation, storage_roots=_delivery_storage_roots(config)):
            raise PromotionRestoreError("A previous publish has unresolved file locations")


def _delivery_storage_roots(config: MediaforceConfig) -> tuple[Path, ...]:
    remote_staging = tuple(Path(host["staging_root"]).expanduser() for host in config.remote_hosts if host.get("staging_root"))
    return config.archive_root, config.staging_root, *config.source_root_map.values(), *remote_staging


def promote_one_item(
        connection: DBClient,
        config: MediaforceConfig,
        item: dict[str, Any],
        *,
        probe_media: Callable[[Path], Any],
        file_fingerprint: Callable[[Path, Any, float | None], str],
        timestamp: Callable[[], str],
        record_event: Callable[[DBClient, int, str, dict[str, Any]], None],
        reserve_preflight: Callable[..., ReservePreflight] = promotion_reserve_preflight,
        active_reserve_waiting_reason: Callable[[DBClient, str | None], str | None] | None = None,
) -> Path:
    recover_pending_delivery(connection, config, int(item["library_item_id"]))
    stage_row = connection.execute(
        select(staged_artifacts).where(staged_artifacts.c.library_item_id == item["library_item_id"])
    ).mappings().fetchone()
    if stage_row is None:
        raise FileNotFoundError(f"No staged artifact found for item {item['library_item_id']}")
    if stage_row.get("promoted_at") is not None:
        return Path(str(stage_row["promoted_path"]))
    # The owner's choice to keep the original wins over any copy made before or despite it.
    if library_item_ids_kept_original(connection, [int(item["library_item_id"])]):
        raise PromotionWaiting(
            "This file is kept original. Undo that on its page to publish this copy.",
            reason_code="kept_original",
        )
    redo_prefix = connection.execute(select(season_redos.c.prefix).join(
        library_items, scope_descendant_filter(library_items.c.rel_path, season_redos.c.prefix)
    ).where(season_redos.c.state == "running", library_items.c.id == item["library_item_id"])).scalar_one_or_none()
    if redo_prefix is not None:
        from mediaforce.encoding.redo_actions import approved_redo_item

        saved = approved_redo_item(config, str(redo_prefix), stage_row)
        if saved is None:
            raise PromotionWaiting("This episode needs a checked replacement made under the approved cartoon look.")
        item = saved
    validation = json.loads(stage_row["validation_json"] or "{}")
    if item.get("redo_season"):
        if not probe_media_path(Path(item["source_path"])).is_file:
            raise PromotionWaiting("The current library file is unavailable.")
    if not validation.get("passed"):
        raise RuntimeError(f"Item {item['library_item_id']} must be validated before promotion")
    # The stage-time record can say "passed" before the size check ever ran, so the hold is enforced here too.
    staged_size_bytes = int_value(stage_row.get("staging_size_bytes"))
    if staged_size_bytes <= 0:
        probe = probe_media_path(Path(str(stage_row["staging_path"])))
        info = probe.checked_info()
        if info is not None and probe.is_file:
            staged_size_bytes = info.st_size
    size_prediction = staged_size_prediction(object_dict(validation), staged_size_bytes)
    if size_prediction is not None and size_prediction["held"]:
        raise PromotionWaiting(
            "It came out far smaller than its sample predicted. Keep it or make it again before it is replaced."
        )
    if stage_row.get("validated_at") is None:
        raise RuntimeError(f"Item {item['library_item_id']} must be validated before promotion")

    source_path = Path(item["source_path"])
    staging_path = Path(stage_row["staging_path"])
    destination_path = source_path.with_suffix(f".{config.output_container}")
    archive_path = config.archive_root / Path(item["rel_path"])
    original_backup = None
    if item.get("redo_backup"):
        verify_redo_input(config, item)
        original_backup = config.archive_root / item["redo_backup"]
        archive_path = _archive_backup_path(original_backup)

    if probe_media_path(destination_path).exists_or_raise() and destination_path != source_path:
        raise FileExistsError(f"Destination already exists: {destination_path}")

    _assert_staged_copy_identity(connection, stage_row)

    reserve = reserve_preflight(
        config,
        source_path=source_path,
        staging_path=staging_path,
        destination_path=destination_path,
        archive_path=archive_path,
    )
    if not reserve.allowed:
        raise PromotionWaiting(reserve.waiting_reason or "Waiting for a measurable free-space reserve.", reason_code="space_reserve")
    # Same-volume renames need no free bytes, so they cannot take space an active encode reserved.
    if any(int_value(required) > 0 for required in object_dict(getattr(reserve, "required_by_volume", {})).values()):
        active_reserve_check = active_reserve_waiting_reason or _active_encode_promotion_waiting_reason
        active_waiting_reason = active_reserve_check(
            connection,
            str(stage_row.get("encode_job_id") or "").strip() or None,
        )
        if active_waiting_reason is not None:
            raise PromotionWaiting(active_waiting_reason, reason_code="space_reserve")

    archive_path.parent.mkdir(parents=True, exist_ok=True)
    destination_path.parent.mkdir(parents=True, exist_ok=True)

    target_outcome = prepare_target_production_outcome(stage_row, item)
    archive_backup_path = _archive_backup_path(archive_path) if probe_media_path(archive_path).exists_or_raise() else None
    operation = prepare_source_publish(
        connection, int(item["library_item_id"]), source_path=source_path, staging_path=staging_path,
        archive_path=archive_path, destination_path=destination_path, backup_path=archive_backup_path,
    )
    if archive_backup_path is not None and not connection.execute(select(source_moves.c.ordinal).where(
        source_moves.c.operation_id == operation, source_moves.c.to_path == str(archive_backup_path),
    )).first():
        archive_backup_path = None
    try:
        apply_source_moves(connection, operation)

        promoted_stat = destination_path.stat()
        promoted_probe = probe_media(destination_path)
        promoted_fingerprint = file_fingerprint(destination_path, promoted_stat, promoted_probe.duration_seconds)
        promoted_content_fingerprint = content_version_fingerprint(destination_path, promoted_stat)
        now = timestamp()
        logical_path = logical_library_rel_path(
            str(item["media_root"]),
            config.source_root_map[str(item["media_root"])],
            destination_path,
        )
        rel_path = logical_path.as_posix()
        parent_dir = logical_path.parent.as_posix()

        commit_source_publish(connection, operation)
        connection.execute(
            update(library_items)
            .where(library_items.c.id == item["library_item_id"])
            .values(
                source_path=str(destination_path),
                missing_since=None,
                rel_path=rel_path,
                parent_dir=parent_dir,
                file_name=destination_path.name,
                container=destination_path.suffix.lower(),
                size_bytes=promoted_stat.st_size,
                mtime_ns=promoted_stat.st_mtime_ns,
                fingerprint=promoted_fingerprint,
                duration_seconds=promoted_probe.duration_seconds,
                video_codec=promoted_probe.video_codec,
                video_bitrate=promoted_probe.video_bitrate,
                width=promoted_probe.width,
                height=promoted_probe.height,
                pix_fmt=promoted_probe.pix_fmt,
                audio_track_count=promoted_probe.audio_track_count,
                subtitle_track_count=promoted_probe.subtitle_track_count,
                english_audio_count=promoted_probe.english_audio_count,
                english_subtitle_count=promoted_probe.english_subtitle_count,
                default_audio_language=promoted_probe.default_audio_language,
                default_subtitle_language=promoted_probe.default_subtitle_language,
                audio_summary_json=promoted_probe.audio_summary_json,
                subtitle_summary_json=promoted_probe.subtitle_summary_json,
                attachment_summary_json=promoted_probe.attachment_summary_json,
                content_version_changed_at=now,
                content_version_fingerprint=promoted_content_fingerprint,
                status="promoted",
                updated_at=now,
                last_seen_at=now,
            )
        )
        connection.execute(
            update(staged_artifacts)
            .where(staged_artifacts.c.library_item_id == item["library_item_id"])
            .values(
                promoted_at=now,
                promoted_path=str(destination_path),
                archived_source_path=str(original_backup or archive_path),
                source_path=item.get("redo_original_path") or stage_row["source_path"] or str(source_path),
                updated_at=now,
            )
        )
        if prefix := item.get("redo_season"):
            finish_redo_file(connection, str(prefix), int(item["library_item_id"]))
        append_target_production_outcome(
            connection, prepared=target_outcome, promoted_at=now,
            promoted_path=str(destination_path), promoted_content_fingerprint=promoted_content_fingerprint,
            promoted_size_bytes=promoted_stat.st_size, promoted_mtime_ns=promoted_stat.st_mtime_ns,
        )
        retained_backup = archive_path if original_backup else archive_backup_path
        if retained_backup is not None:
            record_event(connection, item["library_item_id"], "promotion_rollback_retained", {
                "retained_archive_backup_path": str(retained_backup),
            })
        connection.commit()
    except BaseException as promotion_error:
        try:
            connection.rollback()
        except BaseException as rollback_error:
            LOGGER.warning("Failed to roll back promotion database transaction: %s", rollback_error)
        try:
            if not reconcile_source_publish(connection, operation, storage_roots=_delivery_storage_roots(config)):
                raise RuntimeError("Recorded file locations could not be reconciled")
        except (OSError, OperationalError):
            raise
        except BaseException as restore_error:
            raise PromotionRestoreError(
                f"Promotion failed and filesystem rollback could not restore the original state: {restore_error}"
            ) from promotion_error
        raise
    try:
        record_event(
            connection,
            item["library_item_id"],
            "promotion_completed",
            {
                "promoted_path": str(destination_path),
                "archived_source_path": str(original_backup or archive_path),
                "retained_archive_backup_path": str(retained_backup) if retained_backup else None,
                # Which approval covered this file: a folder's own, or a kind of content's (#1047).
                "approval": item.get("production_approval"),
            },
        )
        connection.commit()
    except Exception as event_error:
        LOGGER.warning("Failed to persist promotion_completed event: %s", event_error)
        try:
            connection.rollback()
        except Exception as rollback_error:
            LOGGER.warning("Failed to roll back promotion event transaction: %s", rollback_error)
    return destination_path


def _active_encode_promotion_waiting_reason(
        connection: DBClient,
        encode_job_id: str | None,
) -> str | None:
    statement = (
        select(encode_jobs.c.job_id)
        .where(encode_jobs.c.status == "running")
        .where(encode_jobs.c.job_kind.in_(("single", "shard")))
        .limit(1)
    )
    if encode_job_id:
        statement = statement.where(encode_jobs.c.job_id != encode_job_id)
    active_job_id = connection.execute(statement).scalar_one_or_none()
    if active_job_id is None:
        return None
    return (
        "Waiting for a running compression to finish, because copying this file could use space it needs."
    )
