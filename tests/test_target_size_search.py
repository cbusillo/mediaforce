import unittest
from pathlib import Path
from statistics import median
from typing import Any
from unittest.mock import patch

from mediaforce.core.type_defs import object_dict
from mediaforce.encoding.quality import QualitySearchResult, QualitySearchWarmStart, SampleEncodeError, SampleEncodeResult
from mediaforce.tuning.compression_intent import (
    CompressionEvidenceRef,
    CompressionIntentV1,
    authorize_compression_change,
)
from mediaforce.tuning.size_goals import SizeGoalIntent
from mediaforce.web.runtime import encode_runtime
from mediaforce.tuning.stream_budget import StreamBudgetLedger, resolve_stream_budget_ledger
from mediaforce.tuning import target_size_search
from mediaforce.tuning.target_size_search import (
    FINAL_RETRY_SKIP_REASONS,
    MAX_BRACKET_FILL_MEASUREMENTS,
    MAX_TARGET_SIZE_CANDIDATES,
    QUALITY_SAFE_BRACKET_MISS_REASON,
    FinalSizeVerification,
    TargetSizeSearchError,
    _straddle_interpolation_probe_crf,
    build_target_size_transform_plan,
    retry_quality_result_for_final_miss,
    search_target_size,
    verify_final_output_size,
)


class TargetSizeSearchTests(unittest.TestCase):
    def test_under_band_sample_requires_confirmed_smaller_intent_and_quality(self) -> None:
        for level, confirmed, score, accepted in (
                ("perceptual_floor", True, 90.0, True),
                ("transparent", True, 90.0, True),
                ("balanced", True, 90.0, False),
                ("reference", True, 90.0, False),
                ("perceptual_floor", False, 90.0, False),
                ("perceptual_floor", True, 79.0, False),
        ):
            with self.subTest(level=level, confirmed=confirmed, score=score):
                def run_sample(_path: Path, **_kwargs: Any) -> SampleEncodeResult:
                    return SampleEncodeResult("VMAF", score, 10.0, 30.0, 100_000_000, "measured")

                kwargs = dict(
                    source_codec="h264", metric_name="vmaf", metric_target=85.0,
                    min_metric_score=80.0, preset=4, pixel_format="yuv420p10le",
                    sample_every="8m", sample_duration="20s", min_crf=18, max_crf=38,
                    svt_params=[], video_filter=None,
                    stream_budget_ledger=self._ledger(target_bytes=140_000_000, source_size_bytes=1_000_000_000),
                    transform_plan=self._transform_plan(), process_controller=None,
                    host=None, quality_temp_dir=None, run_sample_encode=run_sample,
                )
                policy = {
                    "compression_intent_schema_version": 1, "compression_intent": level,
                    "compression_intent_source": "operator", "compression_intent_confirmed": confirmed,
                }
                if not accepted:
                    with self.assertRaises(TargetSizeSearchError):
                        search_target_size(Path("/tmp/source.mkv"), policy, **kwargs)
                    continue
                result = search_target_size(Path("/tmp/source.mkv"), policy, **kwargs)
                trace = result.target_size_trace
                self.assertEqual(trace["selection_reason"], "quality_safe_under_target_accepted_by_intent")
                self.assertFalse(trace["selected_candidate"]["within_sample_band"])
                self.assertTrue(trace["selected_candidate"]["quality_floor_met"])
                self.assertFalse(trace["selected_candidate"]["violates_source_cap"])
                self.assertLessEqual(len(trace["candidates"]), 6)

    def test_sample_band_never_exceeds_the_final_size_limit(self) -> None:
        tight = self._ledger(target_bytes=140_000_000, source_size_bytes=1_000_000_000)
        aligned = self._ledger(
            target_bytes=140_000_000, source_size_bytes=1_000_000_000, final_tolerance_percent=10.0,
        )

        self.assertEqual(target_size_search._sample_bounds(tight), (126_000_000, 147_000_000))
        self.assertEqual(target_size_search._sample_bounds(aligned), (126_000_000, 154_000_000))

    def test_perceptual_floor_selects_130_mb_over_150_mb(self) -> None:
        ledger = self._ledger(
            target_bytes=140_000_000, source_size_bytes=1_000_000_000, final_tolerance_percent=10.0,
        )
        assert ledger.non_video_bytes is not None
        overhead = ledger.non_video_bytes
        measured: list[int] = []
        progress: list[tuple[int, int]] = []

        def run_sample(_source_path: Path, *, crf: float, **_: Any) -> SampleEncodeResult:
            crf_int = int(crf)
            measured.append(crf_int)
            predicted_video_bytes = {
                35: 150_000_000,
                36: 130_000_000,
                37: 120_000_000,
            }[crf_int] - overhead
            score = {35: 90.0, 36: 86.0, 37: 79.0}[crf_int]
            return SampleEncodeResult(
                "VMAF",
                score,
                predicted_video_bytes / 10_000_000,
                30.0,
                predicted_video_bytes,
                f"crf {crf_int}",
            )

        result = search_target_size(
            Path("/tmp/source.mkv"),
            {
                "compression_intent_schema_version": 1,
                "compression_intent": "perceptual_floor",
                "compression_intent_source": "operator",
                "compression_intent_confirmed": True,
            },
            source_codec="h264",
            metric_name="vmaf",
            metric_target=85.0,
            min_metric_score=80.0,
            preset=4,
            pixel_format="yuv420p10le",
            sample_every="8m",
            sample_duration="20s",
            min_crf=18,
            max_crf=38,
            svt_params=[],
            video_filter=None,
            stream_budget_ledger=ledger,
            transform_plan=self._transform_plan(),
            process_controller=None,
            host=None,
            quality_temp_dir=None,
            run_sample_encode=run_sample,
            candidate_progress_callback=lambda completed, total: progress.append((completed, total)),
        )

        self.assertEqual(measured, [35, 36, 37])
        self.assertEqual(progress, [(1, 6), (2, 6), (3, 6)])
        self.assertEqual(result.crf, 36.0)
        self.assertEqual(
            result.target_size_trace["selected_candidate"]["predicted_whole_episode_bytes"],
            130_000_000,
        )

    def test_optional_compression_floor_probe_failure_keeps_valid_candidate(self) -> None:
        ledger = self._ledger(
            target_bytes=140_000_000, source_size_bytes=1_000_000_000, final_tolerance_percent=10.0,
        )
        measured: list[int] = []

        def run_sample(_source_path: Path, *, crf: float, **_: Any) -> SampleEncodeResult:
            crf_int = int(crf)
            measured.append(crf_int)
            if crf_int == 36:
                raise SampleEncodeError("optional floor probe failed")
            return SampleEncodeResult("VMAF", 90.0, 14.6, 30.0, 146_000_000, f"crf {crf_int}")

        result = search_target_size(
            Path("/tmp/source.mkv"),
            {
                "compression_intent_schema_version": 1,
                "compression_intent": "perceptual_floor",
                "compression_intent_source": "operator",
                "compression_intent_confirmed": True,
            },
            source_codec="h264",
            metric_name="vmaf",
            metric_target=85.0,
            min_metric_score=80.0,
            preset=4,
            pixel_format="yuv420p10le",
            sample_every="8m",
            sample_duration="20s",
            min_crf=18,
            max_crf=38,
            svt_params=[],
            video_filter=None,
            stream_budget_ledger=ledger,
            transform_plan=self._transform_plan(),
            process_controller=None,
            host=None,
            quality_temp_dir=None,
            run_sample_encode=run_sample,
        )

        self.assertEqual(measured, [35, 36])
        self.assertEqual(result.crf, 35.0)

    def test_reference_intent_probes_for_higher_fidelity_within_the_cap(self) -> None:
        measured: list[int] = []

        def run_sample(_source_path: Path, *, crf: float, **_: Any) -> SampleEncodeResult:
            crf_int = int(crf)
            measured.append(crf_int)
            predicted_video_bytes = {31: 290_000_000, 30: 310_000_000, 29: 340_000_000}[crf_int]
            return SampleEncodeResult(
                "VMAF",
                {31: 86.0, 30: 88.0, 29: 90.0}[crf_int],
                predicted_video_bytes / 10_000_000,
                30.0,
                predicted_video_bytes,
                f"crf {crf_int}",
            )

        result = search_target_size(
            Path("/tmp/source.mkv"),
            {
                "compression_intent_schema_version": 1,
                "compression_intent": "reference",
                "compression_intent_source": "operator",
                "compression_intent_confirmed": True,
            },
            source_codec="h264",
            metric_name="vmaf",
            metric_target=85.0,
            min_metric_score=80.0,
            preset=4,
            pixel_format="yuv420p10le",
            sample_every="8m",
            sample_duration="20s",
            min_crf=18,
            max_crf=38,
            svt_params=[],
            video_filter=None,
            stream_budget_ledger=self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000),
            transform_plan=self._transform_plan(),
            process_controller=None,
            host=None,
            quality_temp_dir=None,
            run_sample_encode=run_sample,
        )

        self.assertEqual(measured, [31, 30, 29])
        self.assertEqual(result.crf, 30.0)

    def test_directional_intents_skip_warm_start_probe(self) -> None:
        for level in ("reference", "transparent", "perceptual_floor"):
            with self.subTest(level=level):
                seen: list[int] = []

                def run_sample(_source_path: Path, *, crf: float, **_: Any) -> SampleEncodeResult:
                    crf_int = int(crf)
                    seen.append(crf_int)
                    predicted_video_bytes = 1_000_000_000 - 24_000_000 * crf_int
                    return SampleEncodeResult(
                        "VMAF",
                        90.0 - (crf_int - 20) * 0.2,
                        predicted_video_bytes / 10_000_000,
                        30.0,
                        predicted_video_bytes,
                        f"crf {crf_int}",
                    )

                result = search_target_size(
                    Path("/tmp/source.mkv"),
                    {
                        "compression_intent_schema_version": 1,
                        "compression_intent": level,
                        "compression_intent_source": "operator",
                        "compression_intent_confirmed": True,
                    },
                    source_codec="h264",
                    metric_name="vmaf",
                    metric_target=85.0,
                    min_metric_score=80.0,
                    preset=4,
                    pixel_format="yuv420p10le",
                    sample_every="8m",
                    sample_duration="20s",
                    min_crf=18,
                    max_crf=38,
                    svt_params=[],
                    video_filter=None,
                    stream_budget_ledger=self._ledger(
                        target_bytes=300_000_000,
                        source_size_bytes=1_000_000_000,
                    ),
                    transform_plan=self._transform_plan(),
                    process_controller=None,
                    host=None,
                    quality_temp_dir=None,
                    run_sample_encode=run_sample,
                    warm_start=QualitySearchWarmStart(20.0, 20, "qms1_test", "qsc1_test"),
                    expected_search_signature_id="qms1_test",
                )

                self.assertNotIn(20, seen)
                self.assertEqual(result.target_size_trace["warm_start"]["status"], "guard_rejected")
                self.assertFalse(result.target_size_trace["warm_start"]["attempted"])

    def test_trusted_hint_can_satisfy_the_existing_selector_in_one_probe(self) -> None:
        ledger = self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000)
        seen: list[int] = []

        def run_sample(_source_path: Path, *, crf: float, **_: Any) -> SampleEncodeResult:
            crf_int = int(crf)
            seen.append(crf_int)
            predicted_video_bytes = 1_000_000_000 - 28_000_000 * crf_int
            return SampleEncodeResult(
                "VMAF",
                88.0 - (crf_int - 18) * 0.2,
                predicted_video_bytes / 10_000_000,
                30.0,
                predicted_video_bytes,
                f"crf {crf_int}",
                crf_int * 100_000,
            )

        result = search_target_size(
            Path("/tmp/source.mkv"),
            self._policy(),
            source_codec="h264",
            metric_name="vmaf",
            metric_target=85.0,
            min_metric_score=80.0,
            preset=4,
            pixel_format="yuv420p10le",
            sample_every="8m",
            sample_duration="20s",
            min_crf=18,
            max_crf=38,
            svt_params=[],
            video_filter="scale=-2:1080:flags=lanczos",
            stream_budget_ledger=ledger,
            transform_plan=self._transform_plan(video_filter="scale=-2:1080:flags=lanczos"),
            process_controller=None,
            host=None,
            quality_temp_dir=None,
            run_sample_encode=run_sample,
            warm_start=QualitySearchWarmStart(26.0, 26, "qms1_test", "qsc1_test"),
            expected_search_signature_id="qms1_test",
        )

        self.assertEqual(result.crf, 26.0)
        self.assertEqual(seen, [26])
        trace = result.target_size_trace or {}
        self.assertEqual(trace["candidate_count"], 1)
        self.assertEqual(trace["warm_start"]["status"], "accepted")
        self.assertEqual(trace["candidates"][0]["role"], "quality_memory_hint")

    def test_rejected_hint_is_discarded_before_the_full_baseline_search(self) -> None:
        ledger = self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000)

        def run(warm_start: QualitySearchWarmStart | None) -> tuple[QualitySearchResult, list[int]]:
            seen: list[int] = []

            def run_sample(_source_path: Path, *, crf: float, **_: Any) -> SampleEncodeResult:
                crf_int = int(crf)
                seen.append(crf_int)
                predicted_video_bytes = 1_000_000_000 - 28_000_000 * crf_int
                return SampleEncodeResult(
                    "VMAF",
                    88.0 - (crf_int - 18) * 0.2,
                    predicted_video_bytes / 10_000_000,
                    30.0,
                    predicted_video_bytes,
                    f"crf {crf_int}",
                    crf_int * 100_000,
                )

            return search_target_size(
                Path("/tmp/source.mkv"),
                self._policy(),
                source_codec="h264",
                metric_name="vmaf",
                metric_target=85.0,
                min_metric_score=80.0,
                preset=4,
                pixel_format="yuv420p10le",
                sample_every="8m",
                sample_duration="20s",
                min_crf=18,
                max_crf=38,
                svt_params=[],
                video_filter=None,
                stream_budget_ledger=ledger,
                transform_plan=self._transform_plan(),
                process_controller=None,
                host=None,
                quality_temp_dir=None,
                run_sample_encode=run_sample,
                warm_start=warm_start,
                expected_search_signature_id="qms1_test" if warm_start is not None else None,
            ), seen

        baseline, baseline_seen = run(None)
        warmed, warmed_seen = run(QualitySearchWarmStart(20.0, 20, "qms1_test", "qsc1_test"))

        self.assertEqual(warmed.crf, baseline.crf)
        self.assertEqual(baseline_seen, [31, 18, 24, 28, 26])
        self.assertEqual(warmed_seen, [20, *baseline_seen])
        trace = warmed.target_size_trace or {}
        self.assertEqual(
            [candidate["crf"] for candidate in trace["candidates"]],
            [candidate["crf"] for candidate in (baseline.target_size_trace or {})["candidates"]],
        )
        self.assertEqual(trace["warm_start"]["status"], "rejected_fallback")
        self.assertEqual(trace["warm_start"]["baseline_candidate_count"], len(baseline_seen))
        self.assertEqual(trace["candidate_count"], len(warmed_seen))

    def test_failed_launched_hint_probe_counts_as_work_before_baseline_search(self) -> None:
        ledger = self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000)
        seen: list[int] = []

        def run_sample(_source_path: Path, *, crf: float, **_: Any) -> SampleEncodeResult:
            crf_int = int(crf)
            seen.append(crf_int)
            if len(seen) == 1:
                raise SampleEncodeError("probe failed")
            predicted_video_bytes = 1_000_000_000 - 28_000_000 * crf_int
            return SampleEncodeResult(
                "VMAF",
                88.0 - (crf_int - 18) * 0.2,
                predicted_video_bytes / 10_000_000,
                30.0,
                predicted_video_bytes,
                f"crf {crf_int}",
                crf_int * 100_000,
            )

        result = search_target_size(
            Path("/tmp/source.mkv"),
            self._policy(),
            source_codec="h264",
            metric_name="vmaf",
            metric_target=85.0,
            min_metric_score=80.0,
            preset=4,
            pixel_format="yuv420p10le",
            sample_every="8m",
            sample_duration="20s",
            min_crf=18,
            max_crf=38,
            svt_params=[],
            video_filter=None,
            stream_budget_ledger=ledger,
            transform_plan=self._transform_plan(),
            process_controller=None,
            host=None,
            quality_temp_dir=None,
            run_sample_encode=run_sample,
            warm_start=QualitySearchWarmStart(20.0, 20, "qms1_test", "qsc1_test"),
            expected_search_signature_id="qms1_test",
        )

        trace = result.target_size_trace or {}
        self.assertEqual(seen, [20, 31, 18, 24, 28, 26])
        self.assertEqual(trace["candidate_count"], len(seen))
        self.assertEqual(trace["warm_start"]["candidate_count"], 1)
        self.assertEqual(trace["warm_start"]["status"], "probe_error_fallback")

    def test_stale_target_size_signature_is_rejected_before_measurement(self) -> None:
        ledger = self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000)
        seen: list[int] = []

        def run_sample(_source_path: Path, *, crf: float, **_: Any) -> SampleEncodeResult:
            crf_int = int(crf)
            seen.append(crf_int)
            predicted_video_bytes = 1_000_000_000 - 28_000_000 * crf_int
            return SampleEncodeResult(
                "VMAF",
                88.0 - (crf_int - 18) * 0.2,
                predicted_video_bytes / 10_000_000,
                30.0,
                predicted_video_bytes,
                f"crf {crf_int}",
                crf_int * 100_000,
            )

        result = search_target_size(
            Path("/tmp/source.mkv"),
            self._policy(),
            source_codec="h264",
            metric_name="vmaf",
            metric_target=85.0,
            min_metric_score=80.0,
            preset=4,
            pixel_format="yuv420p10le",
            sample_every="8m",
            sample_duration="20s",
            min_crf=18,
            max_crf=38,
            svt_params=[],
            video_filter=None,
            stream_budget_ledger=ledger,
            transform_plan=self._transform_plan(),
            process_controller=None,
            host=None,
            quality_temp_dir=None,
            run_sample_encode=run_sample,
            warm_start=QualitySearchWarmStart(20.0, 20, "qms1_stale", "qsc1_test"),
            expected_search_signature_id="qms1_test",
        )

        trace = result.target_size_trace or {}
        self.assertEqual(seen, [31, 18, 24, 28, 26])
        self.assertEqual(trace["warm_start"]["status"], "guard_rejected")
        self.assertEqual(trace["warm_start"]["candidate_count"], 0)
        self.assertEqual(trace["candidate_count"], len(seen))

    def test_qualified_repeat_corpus_reduces_median_candidate_work_and_search_time(self) -> None:
        candidate_savings: list[float] = []
        time_savings: list[float] = []
        for item_index in range(30):
            ledger = self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000)

            def run(warm_start: QualitySearchWarmStart | None) -> tuple[QualitySearchResult, int, float]:
                calls = 0
                elapsed_seconds = 0.0

                def run_sample(_source_path: Path, *, crf: float, **_: Any) -> SampleEncodeResult:
                    nonlocal calls, elapsed_seconds
                    calls += 1
                    elapsed_seconds += 10.0 + item_index / 100
                    crf_int = int(crf)
                    predicted_video_bytes = 1_000_000_000 - 28_000_000 * crf_int
                    return SampleEncodeResult(
                        "VMAF",
                        88.0 - (crf_int - 18) * 0.2,
                        predicted_video_bytes / 10_000_000,
                        10.0 + item_index / 100,
                        predicted_video_bytes,
                        f"crf {crf_int}",
                        crf_int * 100_000,
                    )

                result = search_target_size(
                    Path(f"/tmp/source-{item_index}.mkv"),
                    self._policy(),
                    source_codec="h264",
                    metric_name="vmaf",
                    metric_target=85.0,
                    min_metric_score=80.0,
                    preset=4,
                    pixel_format="yuv420p10le",
                    sample_every="8m",
                    sample_duration="20s",
                    min_crf=18,
                    max_crf=38,
                    svt_params=[],
                    video_filter=None,
                    stream_budget_ledger=ledger,
                    transform_plan=self._transform_plan(),
                    process_controller=None,
                    host=None,
                    quality_temp_dir=None,
                    run_sample_encode=run_sample,
                    warm_start=warm_start,
                    expected_search_signature_id="qms1_test" if warm_start is not None else None,
                )
                return result, calls, elapsed_seconds

            baseline, baseline_calls, baseline_seconds = run(None)
            warmed, warmed_calls, warmed_seconds = run(
                QualitySearchWarmStart(26.0, 26, "qms1_test", "qsc1_test")
            )
            self.assertEqual(warmed.crf, baseline.crf)
            self.assertGreaterEqual(warmed.score, 80.0)
            candidate_savings.append((baseline_calls - warmed_calls) / baseline_calls)
            time_savings.append((baseline_seconds - warmed_seconds) / baseline_seconds)

        self.assertGreaterEqual(median(candidate_savings), 0.20)
        self.assertGreaterEqual(median(time_savings), 0.20)

    def test_monotonic_curve_selects_candidate_inside_sample_target_band(self) -> None:
        ledger = self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000)
        seen: list[int] = []

        def run_sample(_source_path: Path, *, crf: float, **_: Any) -> SampleEncodeResult:
            crf_int = int(crf)
            seen.append(crf_int)
            predicted_video_bytes = 1_000_000_000 - 28_000_000 * crf_int
            return SampleEncodeResult(
                "VMAF",
                88.0 - (crf_int - 18) * 0.2,
                predicted_video_bytes / 10_000_000,
                30.0,
                predicted_video_bytes,
                f"crf {crf_int}",
                crf_int * 100_000,
            )

        result = search_target_size(
            Path("/tmp/source.mkv"),
            self._policy(),
            source_codec="h264",
            metric_name="vmaf",
            metric_target=85.0,
            min_metric_score=80.0,
            preset=4,
            pixel_format="yuv420p10le",
            sample_every="8m",
            sample_duration="20s",
            min_crf=18,
            max_crf=38,
            svt_params=[],
            video_filter="scale=-2:1080:flags=lanczos",
            stream_budget_ledger=ledger,
            transform_plan=self._transform_plan(video_filter="scale=-2:1080:flags=lanczos"),
            process_controller=None,
            host=None,
            quality_temp_dir=None,
            run_sample_encode=run_sample,
        )

        self.assertEqual(result.crf, 26.0)
        self.assertEqual(seen, [31, 18, 24, 28, 26])
        trace = result.target_size_trace or {}
        self.assertEqual(trace["status"], "selected")
        self.assertEqual(trace["target"]["total_target_bytes"], 300_000_000)
        selected = object_dict(trace["selected_candidate"])
        self.assertEqual(selected["sampled_clip_bytes"], 2_600_000)
        self.assertEqual(selected["predicted_video_bytes"], 272_000_000)
        assert ledger.non_video_bytes is not None
        self.assertEqual(selected["predicted_whole_episode_bytes"], 272_000_000 + ledger.non_video_bytes)
        self.assertEqual(trace["transform_plan"]["cadence_transform"], "none")

    def test_quality_floor_conflict_reports_target_best_reachable_and_floor(self) -> None:
        ledger = self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000)

        def run_sample(_path: Path, *, crf: float, **_kwargs: Any) -> SampleEncodeResult:
            crf_int = int(crf)
            predicted_video_bytes = 1_000_000_000 - 28_000_000 * crf_int
            score = 79.5 if crf_int >= 25 else 82.0
            return SampleEncodeResult("VMAF", score, predicted_video_bytes / 10_000_000, 30.0, predicted_video_bytes, "")

        with self.assertRaises(TargetSizeSearchError) as context:
            search_target_size(
                Path("/tmp/source.mkv"),
                self._policy(),
                source_codec="h264",
                metric_name="vmaf",
                metric_target=85.0,
                min_metric_score=80.0,
                preset=4,
                pixel_format="yuv420p10le",
                sample_every="8m",
                sample_duration="20s",
                min_crf=18,
                max_crf=38,
                svt_params=[],
                video_filter=None,
                stream_budget_ledger=ledger,
                transform_plan=self._transform_plan(),
                process_controller=None,
                host=None,
                quality_temp_dir=None,
                run_sample_encode=run_sample,
            )

        self.assertEqual(context.exception.status, "quality_conflict")
        trace = context.exception.trace
        self.assertEqual(trace["target"]["total_target_bytes"], 300_000_000)
        self.assertEqual(trace["quality_floor"]["minimum"], 80.0)
        assert ledger.non_video_bytes is not None
        self.assertEqual(trace["best_reachable_candidate"]["predicted_whole_episode_bytes"], 328_000_000 + ledger.non_video_bytes)
        self.assertIn("quality floor", str(context.exception).lower())

    def test_under_budget_measurements_that_all_fail_quality_cannot_offer_a_reachable_size(self) -> None:
        ledger = self._ledger(target_bytes=614_349_216, source_size_bytes=5_469_722_455)

        def measure(_source: Path, *, crf: float, **_kwargs: Any) -> SampleEncodeResult:
            size = 73_291_935 if crf == 18 else 17_300_552
            return SampleEncodeResult("VMAF", 47.2, 83.6, 84.0, size, "")

        with self.assertRaises(TargetSizeSearchError) as failed:
            search_target_size(
                Path("episode.mkv"), self._policy(), source_codec="h264", metric_name="vmaf", metric_target=85,
                min_metric_score=80, preset=4, pixel_format="yuv420p10le", sample_every="8m", sample_duration="20s",
                min_crf=18, max_crf=38, svt_params=[], video_filter=None, stream_budget_ledger=ledger,
                transform_plan=self._transform_plan(), process_controller=None, host=None, quality_temp_dir=None,
                run_sample_encode=measure,
            )

        self.assertEqual(failed.exception.status, "needs_review")
        self.assertIsNone(failed.exception.trace["best_reachable_candidate"])
        self.assertTrue(failed.exception.trace["candidates"])

    def test_source_cap_below_target_band_reports_bound_exhaustion_without_sampling(self) -> None:
        ledger = self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000, max_encoded_percent=20)
        calls = 0

        def run_sample(_source_path: Path, *, crf: float, **_: Any) -> SampleEncodeResult:
            nonlocal calls
            calls += 1
            return SampleEncodeResult("VMAF", 90.0, 20.0, 30.0, 200_000_000, "")

        with self.assertRaises(TargetSizeSearchError) as context:
            search_target_size(
                Path("/tmp/source.mkv"),
                self._policy(max_encoded_percent=20),
                source_codec="h264",
                metric_name="vmaf",
                metric_target=85.0,
                min_metric_score=80.0,
                preset=4,
                pixel_format="yuv420p10le",
                sample_every="8m",
                sample_duration="20s",
                min_crf=18,
                max_crf=38,
                svt_params=[],
                video_filter=None,
                stream_budget_ledger=ledger,
                transform_plan=self._transform_plan(),
                process_controller=None,
                host=None,
                quality_temp_dir=None,
                run_sample_encode=run_sample,
                warm_start=QualitySearchWarmStart(26.0, 26, "qms1_test", "qsc1_test"),
                expected_search_signature_id="qms1_test",
            )

        self.assertEqual(calls, 0)
        self.assertEqual(context.exception.status, "bound_exhausted")
        self.assertEqual(context.exception.trace["selection_reason"], "target_lower_bound_exceeds_source_relative_cap")

    def test_size_search_expands_beyond_configured_crf_range_when_measurements_require_it(self) -> None:
        ledger = self._ledger(target_bytes=225_000_000, source_size_bytes=3_000_000_000)
        seen: list[int] = []

        def run_sample(_source_path: Path, *, crf: float, **_: Any) -> SampleEncodeResult:
            crf_int = int(crf)
            seen.append(crf_int)
            predicted_video_bytes = max(50_000_000, 2_025_000_000 - 40_000_000 * crf_int)
            return SampleEncodeResult(
                "VMAF",
                94.0 - max(0, crf_int - 38) * 0.2,
                predicted_video_bytes / 30_000_000,
                30.0,
                predicted_video_bytes,
                f"crf {crf_int}",
            )

        result = search_target_size(
            Path("/tmp/source.mkv"),
            self._policy(),
            source_codec="h264",
            metric_name="vmaf",
            metric_target=85.0,
            min_metric_score=80.0,
            preset=4,
            pixel_format="yuv420p10le",
            sample_every="8m",
            sample_duration="20s",
            min_crf=18,
            max_crf=38,
            search_max_crf=63,
            svt_params=[],
            video_filter=None,
            stream_budget_ledger=ledger,
            transform_plan=self._transform_plan(),
            process_controller=None,
            host=None,
            quality_temp_dir=None,
            run_sample_encode=run_sample,
        )

        self.assertEqual(result.crf, 45.0)
        self.assertIn(45, seen)
        trace = result.target_size_trace or {}
        self.assertEqual(trace["crf_bounds"]["configured_max_crf"], 38)
        self.assertEqual(trace["crf_bounds"]["search_max_crf"], 63)
        self.assertTrue(trace["crf_bounds"]["range_expanded"])
        self.assertTrue(trace["crf_bounds"]["measured_beyond_configured"])
        self.assertTrue(trace["crf_bounds"]["selected_beyond_configured"])

    def test_legacy_target_search_without_explicit_ceiling_preserves_saved_bound(self) -> None:
        ledger = self._ledger(target_bytes=225_000_000, source_size_bytes=3_000_000_000)
        seen: list[int] = []

        with self.assertRaises(TargetSizeSearchError) as context:
            search_target_size(
                Path("/tmp/source.mkv"),
                self._policy(),
                source_codec="h264",
                metric_name="vmaf",
                metric_target=85.0,
                min_metric_score=80.0,
                preset=4,
                pixel_format="yuv420p10le",
                sample_every="8m",
                sample_duration="20s",
                min_crf=18,
                max_crf=38,
                svt_params=[],
                video_filter=None,
                stream_budget_ledger=ledger,
                transform_plan=self._transform_plan(),
                process_controller=None,
                host=None,
                quality_temp_dir=None,
                run_sample_encode=lambda _path, *, crf, **_kwargs: (
                    seen.append(int(crf))
                    or SampleEncodeResult("VMAF", 92.0, 50.0, 30.0, 500_000_000, "")
                ),
            )

        self.assertEqual(context.exception.status, "bound_exhausted")
        self.assertLessEqual(max(seen), 38)
        self.assertFalse(context.exception.trace["crf_bounds"]["range_expanded"])

    def test_arithmetic_impossible_budget_reports_structured_infeasibility(self) -> None:
        ledger = self._ledger(target_bytes=1, source_size_bytes=1_000_000_000)
        with self.assertRaises(TargetSizeSearchError) as context:
            search_target_size(
                Path("/tmp/source.mkv"),
                self._policy(),
                source_codec="h264",
                metric_name="vmaf",
                metric_target=85.0,
                min_metric_score=80.0,
                preset=4,
                pixel_format="yuv420p10le",
                sample_every="8m",
                sample_duration="20s",
                min_crf=18,
                max_crf=38,
                svt_params=[],
                video_filter=None,
                stream_budget_ledger=ledger,
                transform_plan=self._transform_plan(),
                process_controller=None,
                host=None,
                quality_temp_dir=None,
                run_sample_encode=lambda _path, *, crf, **_kwargs: SampleEncodeResult(
                    "VMAF", 90.0, 1.0, 30.0, 1, ""
                ),
            )

        self.assertEqual(context.exception.status, "infeasible")
        self.assertEqual(context.exception.trace["selection_reason"], "arithmetically_infeasible_stream_budget")
        self.assertEqual(context.exception.trace["ledger"]["feasibility_status"], "arithmetically_infeasible")

    def test_non_monotonic_curve_exhausts_bounded_search_as_needs_review(self) -> None:
        ledger = self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000)
        sizes = {
            18: 500_000_000,
            24: 360_000_000,
            28: 370_000_000,
            30: 380_000_000,
            31: 100_000_000,
            38: 400_000_000,
        }

        with self.assertRaises(TargetSizeSearchError) as context:
            search_target_size(
                Path("/tmp/source.mkv"),
                self._policy(),
                source_codec="h264",
                metric_name="vmaf",
                metric_target=85.0,
                min_metric_score=80.0,
                preset=4,
                pixel_format="yuv420p10le",
                sample_every="8m",
                sample_duration="20s",
                min_crf=18,
                max_crf=38,
                svt_params=[],
                video_filter=None,
                stream_budget_ledger=ledger,
                transform_plan=self._transform_plan(),
                process_controller=None,
                host=None,
                quality_temp_dir=None,
                run_sample_encode=lambda _path, *, crf, **_kwargs: SampleEncodeResult(
                    "VMAF", 90.0, 25.0, 30.0, sizes[int(crf)], ""
                ),
            )

        self.assertEqual(context.exception.status, "needs_review")
        self.assertEqual(context.exception.trace["curve"]["shape"], "non_monotonic")
        self.assertEqual(len(context.exception.trace["candidates"]), 6)

    def _bracket_search(
            self,
            between_totals: dict[int, int],
            *,
            bracket_smaller_score: float = 87.4,
    ) -> tuple[list[int], QualitySearchResult | TargetSizeSearchError]:
        """Futurama S08E02's shape: the main budget ends with setting 60 above the band and 63 below it.

        Every setting up to 60 lands above the band and 63 lands below it, so the main search spends
        its whole budget expanding toward 60 and 63 before either setting between them is tried.
        """
        ledger = self._ledger(target_bytes=82_500_000, source_size_bytes=200_000_000)
        non_video = ledger.non_video_bytes or 0
        totals = {63: 74_000_000, **between_totals}
        scores = {60: 92.6, 61: 90.9, 62: 89.1, 63: bracket_smaller_score}
        measured: list[int] = []

        def run_sample(_path: Path, *, crf: float, **_kwargs: Any) -> SampleEncodeResult:
            crf_int = int(crf)
            measured.append(crf_int)
            total = totals.get(crf_int, 88_700_000 + (60 - crf_int) * 1_000_000)
            video = total - non_video
            return SampleEncodeResult("VMAF", scores.get(crf_int, 95.0), video / 10_000_000, 30.0, video, "")

        try:
            result: QualitySearchResult | TargetSizeSearchError = search_target_size(
                Path("/tmp/source.mkv"),
                self._policy(),
                source_codec="h264",
                metric_name="vmaf",
                metric_target=85.0,
                min_metric_score=80.0,
                preset=4,
                pixel_format="yuv420p10le",
                sample_every="8m",
                sample_duration="20s",
                min_crf=18,
                max_crf=38,
                search_max_crf=63,
                svt_params=[],
                video_filter=None,
                stream_budget_ledger=ledger,
                transform_plan=self._transform_plan(),
                process_controller=None,
                host=None,
                quality_temp_dir=None,
                run_sample_encode=run_sample,
            )
        except TargetSizeSearchError as exc:
            result = exc
        lower, upper = target_size_search._sample_bounds(ledger)
        main_budget = measured[:MAX_TARGET_SIZE_CANDIDATES]
        # The stub must reproduce the live trace: the main budget ends on the bracket, both ends quality-safe.
        self.assertEqual(main_budget[-2:], [60, 63])
        self.assertGreater(88_700_000, upper)
        self.assertLess(totals[63], lower)
        return measured, result

    def test_search_measures_settings_between_a_quality_safe_bracket_before_giving_up(self) -> None:
        for between, expected_fill, expected_crf in (
                ({61: 83_600_000, 62: 78_800_000}, [62], 62.0),
                ({61: 80_000_000, 62: 74_100_000}, [62, 61], 61.0),
        ):
            with self.subTest(between=between):
                measured, result = self._bracket_search(between)

                self.assertIsInstance(result, QualitySearchResult)
                assert isinstance(result, QualitySearchResult)
                self.assertEqual(measured[MAX_TARGET_SIZE_CANDIDATES:], expected_fill)
                self.assertEqual(result.crf, expected_crf)
                selected = object_dict(object_dict(result.target_size_trace).get("selected_candidate"))
                self.assertTrue(selected["within_sample_band"])
                self.assertTrue(selected["quality_floor_met"])
                self.assertEqual(selected["role"], "bracket_fill")

    def test_closed_quality_safe_bracket_reports_both_sides_for_the_owner(self) -> None:
        measured, result = self._bracket_search({61: 87_000_000, 62: 74_100_000})

        self.assertIsInstance(result, TargetSizeSearchError)
        assert isinstance(result, TargetSizeSearchError)
        self.assertEqual(measured[MAX_TARGET_SIZE_CANDIDATES:], [62, 61])
        self.assertLessEqual(len(measured), MAX_TARGET_SIZE_CANDIDATES + MAX_BRACKET_FILL_MEASUREMENTS)
        self.assertEqual(result.status, "needs_review")
        self.assertEqual(result.trace["selection_reason"], QUALITY_SAFE_BRACKET_MISS_REASON)
        bracket = result.trace["quality_safe_bracket"]
        self.assertEqual(bracket["larger_candidate"]["crf"], 61.0)
        self.assertEqual(bracket["smaller_candidate"]["crf"], 62.0)
        # Encode recovery reads the search's own message back into the sizes the trace measured.
        analysis = encode_runtime._quality_safe_bracket_miss_analysis(str(result))
        assert analysis is not None
        self.assertEqual(analysis["target_size_bytes"], result.trace["target"]["total_target_bytes"])
        self.assertEqual(
            analysis["proposed_target_size_bytes"], bracket["larger_candidate"]["predicted_whole_episode_bytes"],
        )
        self.assertEqual(
            analysis["smaller_quality_safe_bytes"], bracket["smaller_candidate"]["predicted_whole_episode_bytes"],
        )

    def test_bracket_below_the_quality_floor_is_not_filled(self) -> None:
        measured, result = self._bracket_search({61: 83_600_000, 62: 78_800_000}, bracket_smaller_score=79.0)

        self.assertIsInstance(result, TargetSizeSearchError)
        assert isinstance(result, TargetSizeSearchError)
        self.assertEqual(len(measured), MAX_TARGET_SIZE_CANDIDATES)
        self.assertEqual(result.status, "quality_conflict")
        self.assertNotIn("quality_safe_bracket", result.trace)

    def test_unbracketed_exhaustion_keeps_the_bounded_search_outcome(self) -> None:
        ledger = self._ledger(target_bytes=82_500_000, source_size_bytes=120_000_000)
        _lower, upper = target_size_search._sample_bounds(ledger)
        measured: list[int] = []

        def run_sample(_path: Path, *, crf: float, **_kwargs: Any) -> SampleEncodeResult:
            measured.append(int(crf))
            video = upper + 1_000_000 + (63 - int(crf)) * 100_000
            return SampleEncodeResult("VMAF", 95.0, video / 10_000_000, 30.0, video, "")

        with self.assertRaises(TargetSizeSearchError) as context:
            search_target_size(
                Path("/tmp/source.mkv"),
                self._policy(),
                source_codec="h264",
                metric_name="vmaf",
                metric_target=85.0,
                min_metric_score=80.0,
                preset=4,
                pixel_format="yuv420p10le",
                sample_every="8m",
                sample_duration="20s",
                min_crf=18,
                max_crf=38,
                search_max_crf=63,
                svt_params=[],
                video_filter=None,
                stream_budget_ledger=ledger,
                transform_plan=self._transform_plan(),
                process_controller=None,
                host=None,
                quality_temp_dir=None,
                run_sample_encode=run_sample,
            )

        self.assertEqual(len(measured), MAX_TARGET_SIZE_CANDIDATES)
        self.assertEqual(context.exception.trace["selection_reason"], "bounded_search_exhausted_before_upper_bound")
        self.assertNotIn("quality_safe_bracket", context.exception.trace)

    def test_final_output_verification_allows_only_one_calibrated_retry(self) -> None:
        ledger = self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000)
        verification = verify_final_output_size(ledger, 330_000_000, retry_count=0)
        self.assertEqual(verification.status, "over_target")
        self.assertTrue(verification.retry_allowed)

        quality = search_target_size(
            Path("/tmp/source.mkv"),
            self._policy(),
            source_codec="h264",
            metric_name="vmaf",
            metric_target=85.0,
            min_metric_score=80.0,
            preset=4,
            pixel_format="yuv420p10le",
            sample_every="8m",
            sample_duration="20s",
            min_crf=18,
            max_crf=38,
            svt_params=[],
            video_filter=None,
            stream_budget_ledger=ledger,
            transform_plan=self._transform_plan(),
            process_controller=None,
            host=None,
            quality_temp_dir=None,
            run_sample_encode=lambda _path, *, crf, **_kwargs: SampleEncodeResult(
                "VMAF",
                90.0,
                (1_000_000_000 - 28_000_000 * int(crf)) / 10_000_000,
                30.0,
                1_000_000_000 - 28_000_000 * int(crf),
                "",
            ),
        )
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            predicted_video_bytes = 1_000_000_000 - 28_000_000 * int(crf)
            return SampleEncodeResult(
                "VMAF",
                90.0,
                predicted_video_bytes / 10_000_000,
                30.0,
                predicted_video_bytes,
                "",
            )

        retry_quality = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
        )

        self.assertIsNotNone(retry_quality)
        assert retry_quality is not None
        self.assertEqual(measured_crfs, [27.0])
        self.assertEqual(retry_quality.crf, 27.0)
        retry_curve = retry_quality.target_size_trace["curve"]
        self.assertEqual(retry_curve["candidate_count"], retry_curve["search_candidate_count"] + 1)
        self.assertEqual(retry_curve["final_retry_measurement_count"], 1)

        baseline_trace = dict(quality.target_size_trace or {})
        baseline_candidate_count = max(
            int(baseline_trace.get("candidate_count", 0)),
            len(baseline_trace.get("candidates", [])),
        )
        baseline_trace["candidate_count"] = baseline_candidate_count + 1
        baseline_trace["warm_start"] = {
            "status": "rejected_fallback",
            "attempted": True,
            "candidate_count": 1,
            "baseline_candidate_count": baseline_candidate_count,
            "total_candidate_count": baseline_candidate_count + 1,
        }
        warm_quality = QualitySearchResult(
            crf=quality.crf,
            metric=quality.metric,
            target=quality.target,
            score=quality.score,
            stdout=quality.stdout,
            target_size_trace=baseline_trace,
        )
        warm_retry = retry_quality_result_for_final_miss(
            warm_quality,
            verification,
            measure_candidate=measure_candidate,
        )

        assert warm_retry is not None
        warm_retry_trace = warm_retry.target_size_trace or {}
        self.assertEqual(warm_retry_trace["candidate_count"], baseline_candidate_count + 2)
        self.assertEqual(warm_retry_trace["warm_start"]["baseline_candidate_count"], baseline_candidate_count + 1)
        self.assertEqual(warm_retry_trace["warm_start"]["total_candidate_count"], baseline_candidate_count + 2)
        exhausted = verify_final_output_size(ledger, 330_000_000, retry_count=1)
        self.assertFalse(exhausted.retry_allowed)
        self.assertIsNone(retry_quality_result_for_final_miss(quality, exhausted, measure_candidate=measure_candidate))
        self.assertEqual(measured_crfs, [27.0, 27.0])

    def test_final_output_retry_measures_bounded_probe_without_directional_candidate(self) -> None:
        selected = {
            "attempt": 1,
            "role": "target_seed",
            "crf": 34.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 97.3840103149414,
            "quality_floor_met": True,
            "predicted_video_bytes": 41_721_764,
            "predicted_whole_episode_bytes": 52_718_037,
            "violates_source_cap": False,
        }
        quality = QualitySearchResult(
            crf=34.0,
            metric="VMAF",
            target=85.0,
            score=97.3840103149414,
            stdout="target-size-search",
            target_size_trace={
                "status": "selected",
                "selection_reason": "candidate_inside_sample_projection_band",
                "target": {
                    "total_target_bytes": 48_673_111,
                    "non_video_bytes": 10_996_273,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": 187_866_159},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "crf_bounds": {"min_crf": 18, "max_crf": 38},
                "curve": {"shape": "single_point", "candidate_count": 1, "max_candidates": 6},
                "candidate_count": 1,
                "candidates": [selected],
                "selected_candidate": selected,
            },
        )
        verification = FinalSizeVerification(
            status="over_target",
            target_size_bytes=48_673_111,
            lower_bound_bytes=46_239_455,
            upper_bound_bytes=51_106_767,
            actual_output_bytes=53_800_650,
            tolerance_percent=5.0,
            retry_allowed=True,
            retry_reason="A bounded measured retry is allowed for this final-size miss.",
        )
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            if crf == 35.0:
                return SampleEncodeResult(
                    "VMAF",
                    97.33049011230469,
                    38.62244546598034,
                    405.0,
                    39_391_501,
                    "crf 35",
                )
            self.assertEqual(crf, 36.0)
            return SampleEncodeResult("VMAF", 97.2, 37.0, 390.0, 37_200_000, "crf 36")

        retry = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
        )

        assert retry is not None
        retry_trace = retry.target_size_trace or {}
        self.assertEqual(measured_crfs, [35.0, 36.0])
        self.assertEqual(retry.crf, 36.0)
        self.assertEqual(retry_trace["selection_reason"], "calibrated_final_size_retry_candidate")
        self.assertEqual(retry_trace["selected_candidate"]["role"], "final_retry_measurement")
        self.assertEqual(retry_trace["final_retry_calibration"]["strategy"], "bounded_directional_probe")
        self.assertEqual(retry_trace["final_retry_calibration"]["probe_from_crf"], 34.0)
        self.assertIsNone(retry_trace["final_retry_calibration"]["bracket_crf"])
        self.assertEqual(retry_trace["curve"]["shape"], "monotonic")
        self.assertEqual(retry_trace["curve"]["final_retry_measurement_count"], 2)
        self.assertEqual(retry_trace["final_retry_calibration"]["measurement_count"], 2)
        self.assertEqual(
            [measurement["crf"] for measurement in retry_trace["final_retry_calibration"]["measurements"]],
            [35.0, 36.0],
        )
        self.assertEqual(
            [measurement["status"] for measurement in retry_trace["final_retry_calibration"]["measurements"]],
            ["rejected", "selected"],
        )

    def test_final_output_retry_stops_when_first_probe_crosses_target_band(self) -> None:
        selected = {
            "crf": 34.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 1_000_000,
            "predicted_whole_episode_bytes": 5_000_000,
            "violates_source_cap": False,
        }
        quality = QualitySearchResult(
            crf=34.0,
            metric="VMAF",
            target=85.0,
            score=86.0,
            stdout="target-size-search",
            target_size_trace={
                "status": "selected",
                "selection_reason": "candidate_inside_sample_projection_band",
                "target": {
                    "total_target_bytes": 5_000_000,
                    "non_video_bytes": 4_000_000,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": 10_000_000},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "crf_bounds": {"min_crf": 18, "max_crf": 63},
                "curve": {"shape": "single_point", "candidate_count": 1, "max_candidates": 6},
                "candidates": [selected],
                "selected_candidate": selected,
            },
        )
        verification = FinalSizeVerification(
            status="over_target",
            target_size_bytes=5_000_000,
            lower_bound_bytes=4_750_000,
            upper_bound_bytes=5_250_000,
            actual_output_bytes=5_400_000,
            tolerance_percent=5.0,
            retry_allowed=True,
            retry_reason="A bounded measured retry is allowed for this final-size miss.",
        )
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            self.assertEqual(crf, 37.0)
            return SampleEncodeResult("VMAF", 84.0, 40.0, 30.0, 500_000, "crossed band")

        retry = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
        )

        self.assertIsNone(retry)
        retry_trace = quality.target_size_trace or {}
        self.assertEqual(measured_crfs, [37.0])
        self.assertEqual(retry_trace["selection_reason"], "final_retry_measurement_outside_final_band")
        self.assertEqual(retry_trace["final_retry_calibration"]["measurement_count"], 1)
        self.assertEqual(
            retry_trace["final_retry_calibration"]["measurements"][0]["size_status"],
            "under_target",
        )

    def test_final_output_retry_extrapolates_one_probe_past_uncalibrated_direction(self) -> None:
        selected = {
            "attempt": 3,
            "role": "refine",
            "crf": 26.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 97.29299926757812,
            "quality_floor_met": True,
            "predicted_video_bytes": 36_969_414,
            "predicted_whole_episode_bytes": 47_965_019,
            "violates_source_cap": False,
        }
        directional = {
            "attempt": 1,
            "role": "target_seed",
            "crf": 34.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 97.06780242919922,
            "quality_floor_met": True,
            "predicted_video_bytes": 23_871_432,
            "predicted_whole_episode_bytes": 34_867_037,
            "violates_source_cap": False,
        }
        quality = QualitySearchResult(
            crf=26.0,
            metric="VMAF",
            target=85.0,
            score=97.29299926757812,
            stdout="target-size-search",
            target_size_trace={
                "status": "selected",
                "selection_reason": "candidate_inside_sample_projection_band",
                "target": {
                    "total_target_bytes": 48_673_111,
                    "non_video_bytes": 10_995_605,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": 195_898_925},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "crf_bounds": {"min_crf": 18, "max_crf": 38},
                "curve": {"shape": "monotonic", "candidate_count": 2, "max_candidates": 6},
                "candidate_count": 2,
                "candidates": [directional, selected],
                "selected_candidate": selected,
            },
        )
        verification = FinalSizeVerification(
            status="over_target",
            target_size_bytes=48_673_111,
            lower_bound_bytes=46_239_455,
            upper_bound_bytes=51_106_767,
            actual_output_bytes=79_211_899,
            tolerance_percent=5.0,
            retry_allowed=True,
            retry_reason="A bounded measured retry is allowed for this final-size miss.",
        )
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            return SampleEncodeResult("VMAF", 94.0, 40.0, 30.0, 20_400_000, "crf 37")

        retry = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
        )

        assert retry is not None
        retry_trace = retry.target_size_trace or {}
        self.assertEqual(measured_crfs, [37.0])
        self.assertEqual(retry.crf, 37.0)
        self.assertEqual(retry_trace["final_retry_calibration"]["strategy"], "bounded_directional_probe")
        self.assertEqual(retry_trace["final_retry_calibration"]["probe_from_crf"], 34.0)

    def test_non_monotonic_trace_can_reuse_existing_calibrated_candidate(self) -> None:
        selected = {
            "crf": 34.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 1_000_000,
            "predicted_whole_episode_bytes": 5_000_000,
            "violates_source_cap": False,
        }
        calibrated_candidate = {
            "crf": 38.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 84.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 750_000,
            "predicted_whole_episode_bytes": 4_750_000,
            "violates_source_cap": False,
        }
        quality = QualitySearchResult(
            crf=34.0,
            metric="VMAF",
            target=85.0,
            score=86.0,
            stdout="target-size-search",
            target_size_trace={
                "status": "selected",
                "selection_reason": "candidate_inside_sample_projection_band",
                "target": {
                    "total_target_bytes": 5_000_000,
                    "non_video_bytes": 4_000_000,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": 10_000_000},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "curve": {"shape": "non_monotonic"},
                "candidates": [selected, calibrated_candidate],
                "selected_candidate": selected,
            },
        )
        verification = FinalSizeVerification(
            status="over_target",
            target_size_bytes=5_000_000,
            lower_bound_bytes=4_750_000,
            upper_bound_bytes=5_250_000,
            actual_output_bytes=5_400_000,
            tolerance_percent=5.0,
            retry_allowed=True,
            retry_reason="A bounded measured retry is allowed for this final-size miss.",
        )

        retry = retry_quality_result_for_final_miss(quality, verification)

        assert retry is not None
        self.assertEqual(retry.crf, 38.0)
        self.assertEqual(retry.target_size_trace["selection_reason"], "calibrated_final_size_retry_candidate")

    def test_under_target_probe_respects_known_source_cap_boundary(self) -> None:
        selected = {
            "crf": 28.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 600_000,
            "predicted_whole_episode_bytes": 4_600_000,
            "violates_source_cap": False,
        }
        safe_directional = {
            "crf": 27.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.5,
            "quality_floor_met": True,
            "predicted_video_bytes": 700_000,
            "predicted_whole_episode_bytes": 4_700_000,
            "violates_source_cap": False,
        }
        cap_boundary = {
            "crf": 24.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 1_400_000,
            "predicted_whole_episode_bytes": 5_400_000,
            "violates_source_cap": True,
        }
        quality = QualitySearchResult(
            crf=28.0,
            metric="VMAF",
            target=85.0,
            score=86.0,
            stdout="target-size-search",
            target_size_trace={
                "status": "selected",
                "selection_reason": "candidate_inside_sample_projection_band",
                "target": {
                    "total_target_bytes": 5_000_000,
                    "non_video_bytes": 4_000_000,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": 1_300_000},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "crf_bounds": {"min_crf": 18, "max_crf": 38},
                "curve": {"shape": "monotonic"},
                "candidates": [cap_boundary, safe_directional, selected],
                "selected_candidate": selected,
            },
        )
        verification = FinalSizeVerification(
            status="under_target",
            target_size_bytes=5_000_000,
            lower_bound_bytes=4_750_000,
            upper_bound_bytes=5_250_000,
            actual_output_bytes=4_600_000,
            tolerance_percent=5.0,
            retry_allowed=True,
            retry_reason="A bounded measured retry is allowed for this final-size miss.",
        )
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            return SampleEncodeResult("VMAF", 87.0, 40.0, 30.0, 1_000_000, "bounded under-target")

        retry = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
            compression_intent=CompressionIntentV1("balanced", "operator", True),
        )

        assert retry is not None
        self.assertEqual(measured_crfs, [25.0])
        self.assertEqual(retry.crf, 25.0)

    def test_under_target_retry_uses_measured_secant_probe(self) -> None:
        selected = {
            "crf": 28.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 600_000,
            "predicted_whole_episode_bytes": 4_600_000,
            "violates_source_cap": False,
        }
        safe_directional = {
            "crf": 27.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.5,
            "quality_floor_met": True,
            "predicted_video_bytes": 700_000,
            "predicted_whole_episode_bytes": 4_700_000,
            "violates_source_cap": False,
        }
        quality = QualitySearchResult(
            crf=28.0,
            metric="VMAF",
            target=85.0,
            score=86.0,
            stdout="target-size-search",
            target_size_trace={
                "status": "selected",
                "selection_reason": "candidate_inside_sample_projection_band",
                "target": {
                    "total_target_bytes": 5_000_000,
                    "non_video_bytes": 4_000_000,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": 2_000_000},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "crf_bounds": {"min_crf": 18, "max_crf": 38},
                "curve": {"shape": "monotonic"},
                "candidates": [safe_directional, selected],
                "selected_candidate": selected,
            },
        )
        verification = FinalSizeVerification(
            status="under_target",
            target_size_bytes=5_000_000,
            lower_bound_bytes=4_750_000,
            upper_bound_bytes=5_250_000,
            actual_output_bytes=4_600_000,
            tolerance_percent=5.0,
            retry_allowed=True,
            retry_reason="A bounded measured retry is allowed for this final-size miss.",
        )
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            if crf == 25.0:
                return SampleEncodeResult("VMAF", 87.0, 40.0, 30.0, 740_000, "still under")
            self.assertEqual(crf, 21.0)
            return SampleEncodeResult("VMAF", 88.0, 40.0, 30.0, 1_000_000, "inside band")

        retry = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
            compression_intent=CompressionIntentV1("balanced", "operator", True),
        )

        assert retry is not None
        self.assertEqual(measured_crfs, [25.0, 21.0])
        self.assertEqual(retry.crf, 21.0)
        self.assertEqual(retry.target_size_trace["final_retry_calibration"]["measurement_count"], 2)
        self.assertEqual(
            [measurement["placement"] for measurement in retry.target_size_trace["final_retry_calibration"]["measurements"]],
            ["directional_seed", "measured_secant"],
        )

    def test_directional_probe_does_not_escape_exhausted_step_window(self) -> None:
        selected = {
            "crf": 30.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 1_400_000,
            "predicted_whole_episode_bytes": 5_400_000,
            "violates_source_cap": False,
        }
        near_flat = {
            "crf": 32.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 85.5,
            "quality_floor_met": True,
            "predicted_video_bytes": 1_397_000,
            "predicted_whole_episode_bytes": 5_397_000,
            "violates_source_cap": False,
        }
        incompatible_measured = [
            {
                "crf": float(crf),
                "metric": "XPSNR",
                "metric_target": 41.0,
                "metric_score": 42.0,
                "quality_floor_met": True,
                "predicted_video_bytes": 1_397_000 - crf,
                "predicted_whole_episode_bytes": 5_397_000 - crf,
                "violates_source_cap": False,
            }
            for crf in range(33, 39)
        ]
        quality = QualitySearchResult(
            crf=30.0,
            metric="VMAF",
            target=85.0,
            score=86.0,
            stdout="target-size-search",
            target_size_trace={
                "status": "selected",
                "selection_reason": "candidate_inside_sample_projection_band",
                "target": {
                    "total_target_bytes": 5_000_000,
                    "non_video_bytes": 4_000_000,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": 10_000_000},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "crf_bounds": {"min_crf": 18, "max_crf": 63},
                "curve": {"shape": "monotonic"},
                "candidates": [selected, near_flat, *incompatible_measured],
                "selected_candidate": selected,
            },
        )
        verification = FinalSizeVerification(
            status="over_target",
            target_size_bytes=5_000_000,
            lower_bound_bytes=4_750_000,
            upper_bound_bytes=5_250_000,
            actual_output_bytes=5_400_000,
            tolerance_percent=5.0,
            retry_allowed=True,
            retry_reason="A bounded measured retry is allowed for this final-size miss.",
        )

        retry = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=lambda _crf: self.fail("Exhausted step windows must fail closed"),
        )

        self.assertIsNone(retry)
        retry_trace = quality.target_size_trace or {}
        self.assertEqual(retry_trace["selection_reason"], "final_retry_skipped_no_calibrated_bracket")

    def test_directional_probe_caps_near_flat_curve_extrapolation(self) -> None:
        selected = {
            "crf": 30.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 1_400_000,
            "predicted_whole_episode_bytes": 5_400_000,
            "violates_source_cap": False,
        }
        near_flat = {
            "crf": 32.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 85.5,
            "quality_floor_met": True,
            "predicted_video_bytes": 1_397_000,
            "predicted_whole_episode_bytes": 5_397_000,
            "violates_source_cap": False,
        }
        quality = QualitySearchResult(
            crf=30.0,
            metric="VMAF",
            target=85.0,
            score=86.0,
            stdout="target-size-search",
            target_size_trace={
                "status": "selected",
                "selection_reason": "candidate_inside_sample_projection_band",
                "target": {
                    "total_target_bytes": 5_000_000,
                    "non_video_bytes": 4_000_000,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": 10_000_000},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "crf_bounds": {"min_crf": 18, "max_crf": 63},
                "curve": {"shape": "monotonic"},
                "candidates": [selected, near_flat],
                "selected_candidate": selected,
            },
        )
        verification = FinalSizeVerification(
            status="over_target",
            target_size_bytes=5_000_000,
            lower_bound_bytes=4_750_000,
            upper_bound_bytes=5_250_000,
            actual_output_bytes=5_400_000,
            tolerance_percent=5.0,
            retry_allowed=True,
            retry_reason="A bounded measured retry is allowed for this final-size miss.",
        )
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            return SampleEncodeResult("VMAF", 84.0, 40.0, 30.0, 1_000_000, "capped probe")

        retry = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
        )

        assert retry is not None
        self.assertEqual(measured_crfs, [38.0])
        self.assertEqual(retry.crf, 38.0)

    def test_final_output_retry_measures_interpolated_crf_from_actual_output(self) -> None:
        target_size_bytes = 374_403_556
        non_video_bytes = 66_775_402
        selected = {
            "attempt": 3,
            "role": "refine",
            "crf": 34.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 93.9602279663086,
            "quality_floor_met": True,
            "predicted_video_bytes": 273_124_145,
            "predicted_whole_episode_bytes": 339_899_547,
            "violates_source_cap": False,
        }
        bracket = {
            "attempt": 2,
            "role": "refine",
            "crf": 38.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 92.91368865966797,
            "quality_floor_met": True,
            "predicted_video_bytes": 216_536_877,
            "predicted_whole_episode_bytes": 283_312_279,
            "violates_source_cap": False,
        }
        quality = QualitySearchResult(
            crf=34.0,
            metric="VMAF",
            target=85.0,
            score=93.9602279663086,
            stdout="target-size-search",
            target_size_trace={
                "schema_version": 1,
                "status": "selected",
                "target": {
                    "total_target_bytes": target_size_bytes,
                    "non_video_bytes": non_video_bytes,
                    "sample_projection_tolerance_percent": 10.0,
                    "final_output_tolerance_percent": 5.0,
                },
                "source_cap": {"video_cap_bytes": 649_576_742},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "candidates": [bracket, selected],
                "selected_candidate": selected,
            },
        )
        ledger = self._ledger(target_bytes=target_size_bytes, source_size_bytes=895_440_181)
        verification = verify_final_output_size(ledger, 406_928_998, retry_count=0)
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            return SampleEncodeResult(
                metric="VMAF",
                score=93.41461181640625,
                predicted_encode_percent=30.53648895336881,
                predicted_encode_seconds=7562.0,
                predicted_encode_size_bytes=240_554_519,
                stdout="crf 36 measured",
            )

        retry_quality = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
        )

        self.assertIsNotNone(retry_quality)
        assert retry_quality is not None
        self.assertEqual(measured_crfs, [36.0])
        self.assertEqual(retry_quality.crf, 36.0)
        self.assertEqual(retry_quality.score, 93.41461181640625)
        retry_trace = retry_quality.target_size_trace or {}
        self.assertEqual(retry_trace["selection_reason"], "calibrated_final_size_retry_candidate")
        self.assertEqual(
            retry_trace["final_retry_calibration"]["calibrated_predicted_whole_episode_bytes"],
            366_366_215,
        )
        self.assertEqual(retry_trace["selected_candidate"]["role"], "final_retry_measurement")

    def test_final_output_retry_rejects_interpolated_sample_below_quality_floor(self) -> None:
        selected = {
            "crf": 30.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 1_000_000,
            "predicted_whole_episode_bytes": 5_000_000,
            "violates_source_cap": False,
        }
        bracket = {
            "crf": 34.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 82.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 200_000,
            "predicted_whole_episode_bytes": 4_200_000,
            "violates_source_cap": False,
        }
        quality = QualitySearchResult(
            crf=30.0,
            metric="VMAF",
            target=85.0,
            score=86.0,
            stdout="target-size-search",
            target_size_trace={
                "target": {
                    "total_target_bytes": 5_000_000,
                    "non_video_bytes": 4_000_000,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": 10_000_000},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "candidates": [selected, bracket],
                "selected_candidate": selected,
            },
        )
        verification = verify_final_output_size(
            self._ledger(target_bytes=5_000_000, source_size_bytes=20_000_000),
            5_400_000,
            retry_count=0,
        )

        retry_quality = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=lambda _crf: SampleEncodeResult(
                "VMAF", 79.9, 20.0, 30.0, 800_000, "below floor"
            ),
        )

        self.assertIsNone(retry_quality)
        rejection_trace = quality.target_size_trace or {}
        self.assertEqual(rejection_trace["selection_reason"], "final_retry_measurement_below_quality_floor")
        self.assertEqual(rejection_trace["final_retry_calibration"]["status"], "rejected")
        self.assertEqual(rejection_trace["candidates"][-1]["role"], "final_retry_measurement")

    def test_final_output_retry_interpolates_lower_crf_for_under_target_output(self) -> None:
        intent = CompressionIntentV1("balanced", "test", True)
        evidence = CompressionEvidenceRef(
            kind="measured_item_variance",
            evidence_id="ev1",
            intent_id=intent.semantic_id,
            source_id="source-1",
            policy_hash="policy-1",
            job_id="job-1",
        )
        authorization = authorize_compression_change(
            intent,
            authoritative_anchor_bytes=4_600_000,
            candidate_bytes=5_000_000,
            evidence=(evidence,),
            source_id="source-1",
            policy_hash="policy-1",
            job_id="job-1",
        )
        selected = {
            "crf": 34.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 1_000_000,
            "predicted_whole_episode_bytes": 5_000_000,
            "violates_source_cap": False,
        }
        bracket = {
            "crf": 30.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.5,
            "quality_floor_met": True,
            "predicted_video_bytes": 2_333_333,
            "predicted_whole_episode_bytes": 6_333_333,
            "violates_source_cap": True,
        }
        quality = QualitySearchResult(
            crf=34.0,
            metric="VMAF",
            target=85.0,
            score=86.0,
            stdout="target-size-search",
            target_size_trace={
                "target": {
                    "total_target_bytes": 5_000_000,
                    "non_video_bytes": 4_000_000,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": 1_500_000},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "candidates": [selected, bracket],
                "selected_candidate": selected,
            },
        )
        verification = verify_final_output_size(
            self._ledger(target_bytes=5_000_000, source_size_bytes=20_000_000),
            4_600_000,
            retry_count=0,
            compression_intent=intent,
            compression_evidence=evidence,
            compression_authorization=authorization,
        )
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            return SampleEncodeResult("VMAF", 86.2, 20.0, 30.0, 1_700_000, "measured")

        retry_quality = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
            compression_intent=intent,
        )

        self.assertIsNotNone(retry_quality)
        assert retry_quality is not None
        self.assertEqual(measured_crfs, [32.0])
        self.assertEqual(retry_quality.crf, 32.0)
        self.assertEqual(
            retry_quality.target_size_trace["final_retry_calibration"][
                "calibrated_predicted_whole_episode_bytes"
            ],
            5_020_000,
        )
        self.assertTrue(retry_quality.target_size_trace["selected_candidate"]["sample_projection_violates_source_cap"])
        self.assertFalse(retry_quality.target_size_trace["selected_candidate"]["violates_source_cap"])
        self.assertTrue(retry_quality.target_size_trace["selected_candidate"]["within_calibrated_final_band"])

    def test_balanced_under_target_retry_rejects_a_larger_lower_quality_candidate(self) -> None:
        intent = CompressionIntentV1("balanced", "operator", True)
        evidence = CompressionEvidenceRef(
            kind="measured_item_variance",
            evidence_id="ev1",
            intent_id=intent.semantic_id,
            source_id="source-1",
            policy_hash="policy-1",
            job_id="job-1",
        )
        authorization = authorize_compression_change(
            intent,
            authoritative_anchor_bytes=4_600_000,
            candidate_bytes=5_000_000,
            evidence=(evidence,),
            source_id="source-1",
            policy_hash="policy-1",
            job_id="job-1",
        )
        selected = {
            "crf": 34.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 90.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 1_000_000,
            "predicted_whole_episode_bytes": 5_000_000,
            "violates_source_cap": False,
        }
        lower_quality_larger = {
            "crf": 33.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 81.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 1_700_000,
            "predicted_whole_episode_bytes": 5_700_000,
            "violates_source_cap": False,
        }
        quality = QualitySearchResult(
            crf=34.0,
            metric="VMAF",
            target=85.0,
            score=90.0,
            stdout="target-size-search",
            target_size_trace={
                "target": {
                    "total_target_bytes": 5_000_000,
                    "non_video_bytes": 4_000_000,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": 10_000_000},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "candidates": [selected, lower_quality_larger],
                "selected_candidate": selected,
            },
        )
        verification = verify_final_output_size(
            self._ledger(target_bytes=5_000_000, source_size_bytes=20_000_000),
            4_600_000,
            compression_intent=intent,
            compression_evidence=evidence,
            compression_authorization=authorization,
        )

        retry = retry_quality_result_for_final_miss(
            quality,
            verification,
            compression_intent=intent,
        )

        self.assertIsNone(retry)

    def test_perceptual_floor_does_not_retry_an_under_target_result_upward(self) -> None:
        verification = verify_final_output_size(
            self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000),
            280_000_000,
            retry_count=0,
            compression_intent=CompressionIntentV1("perceptual_floor", "operator", True),
        )

        self.assertEqual(verification.status, "under_target")
        self.assertFalse(verification.retry_allowed)
        self.assertIn("accepts this smaller result", verification.retry_reason or "")
        self.assertTrue(verification.passed)

    def test_transparent_intent_does_not_retry_an_under_target_result_upward(self) -> None:
        verification = verify_final_output_size(
            self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000),
            280_000_000,
            retry_count=0,
            compression_intent=CompressionIntentV1("transparent", "operator", True),
        )

        self.assertEqual(verification.status, "under_target")
        self.assertFalse(verification.retry_allowed)
        self.assertIn("accepts this smaller result", verification.retry_reason or "")
        self.assertTrue(verification.passed)

    def test_balanced_under_target_retry_requires_typed_authorization(self) -> None:
        intent = CompressionIntentV1("balanced", "operator", True)
        ledger = self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000)

        blocked = verify_final_output_size(
            ledger,
            280_000_000,
            retry_count=0,
            compression_intent=intent,
        )
        evidence = CompressionEvidenceRef(
            kind="measured_item_variance",
            evidence_id="ev1",
            intent_id=intent.semantic_id,
            source_id="source-1",
            policy_hash="policy-1",
            job_id="job-1",
        )
        authorization = authorize_compression_change(
            intent,
            authoritative_anchor_bytes=280_000_000,
            candidate_bytes=300_000_000,
            evidence=(evidence,),
            source_id="source-1",
            policy_hash="policy-1",
            job_id="job-1",
        )
        allowed = verify_final_output_size(
            ledger,
            280_000_000,
            retry_count=0,
            compression_intent=intent,
            compression_evidence=evidence,
            compression_authorization=authorization,
        )

        self.assertFalse(blocked.retry_allowed)
        self.assertIn("requires typed current-run evidence", blocked.retry_reason or "")
        self.assertTrue(allowed.retry_allowed)
        self.assertEqual(allowed.compression_authorization["outcome"], "authorized")

    def test_balanced_keeps_an_under_target_result_that_already_meets_the_quality_target(self) -> None:
        intent = CompressionIntentV1("balanced", "operator", True)
        ledger = self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000)
        evidence = CompressionEvidenceRef(
            kind="measured_item_variance",
            evidence_id="ev1",
            intent_id=intent.semantic_id,
            source_id="source-1",
            policy_hash="policy-1",
            job_id="job-1",
        )
        authorization = authorize_compression_change(
            intent,
            authoritative_anchor_bytes=280_000_000,
            candidate_bytes=300_000_000,
            evidence=(evidence,),
            source_id="source-1",
            policy_hash="policy-1",
            job_id="job-1",
        )

        kept = verify_final_output_size(
            ledger,
            280_000_000,
            compression_intent=intent,
            compression_evidence=evidence,
            compression_authorization=authorization,
            quality_target_met=True,
        )
        below_quality_target = verify_final_output_size(
            ledger,
            280_000_000,
            compression_intent=intent,
            compression_evidence=evidence,
            compression_authorization=authorization,
            quality_target_met=False,
        )
        over_target = verify_final_output_size(
            ledger, 330_000_000, compression_intent=intent, quality_target_met=True,
        )
        reference = verify_final_output_size(
            ledger,
            280_000_000,
            compression_intent=CompressionIntentV1("reference", "operator", True),
            quality_target_met=True,
        )
        unconfirmed = verify_final_output_size(ledger, 280_000_000, quality_target_met=True)

        self.assertTrue(kept.passed)
        self.assertFalse(kept.retry_allowed)
        self.assertIn("no measured benefit", kept.retry_reason or "")
        self.assertTrue(below_quality_target.retry_allowed)
        self.assertFalse(below_quality_target.passed)
        self.assertEqual((over_target.status, over_target.retry_allowed, over_target.passed), ("over_target", True, False))
        self.assertFalse(reference.passed)
        self.assertFalse(unconfirmed.passed)

    def test_under_target_retry_rejects_non_finite_selected_quality(self) -> None:
        selected = {
            "crf": 34.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": float("nan"),
            "quality_floor_met": True,
            "predicted_video_bytes": 1_000_000,
            "predicted_whole_episode_bytes": 5_000_000,
            "violates_source_cap": False,
        }
        quality = QualitySearchResult(
            crf=34.0,
            metric="VMAF",
            target=85.0,
            score=float("nan"),
            stdout="target-size-search",
            target_size_trace={
                "status": "selected",
                "selection_reason": "candidate_inside_sample_projection_band",
                "target": {
                    "total_target_bytes": 5_000_000,
                    "non_video_bytes": 4_000_000,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": 10_000_000},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "crf_bounds": {"min_crf": 18, "max_crf": 38},
                "curve": {"shape": "single_point"},
                "candidates": [selected],
                "selected_candidate": selected,
            },
        )
        verification = FinalSizeVerification(
            status="under_target",
            target_size_bytes=5_000_000,
            lower_bound_bytes=4_750_000,
            upper_bound_bytes=5_250_000,
            actual_output_bytes=4_600_000,
            tolerance_percent=5.0,
            retry_allowed=True,
            retry_reason="A bounded measured retry is allowed for this final-size miss.",
        )

        retry = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=lambda _crf: self.fail("Malformed anchor quality must not be measured"),
            compression_intent=CompressionIntentV1("balanced", "operator", True),
        )

        self.assertIsNone(retry)
        retry_trace = quality.target_size_trace or {}
        self.assertEqual(retry_trace["selection_reason"], "final_retry_skipped_invalid_trace_inputs")
        self.assertIn(
            "selected_candidate.metric_score",
            retry_trace["final_retry_skip"]["invalid_inputs"],
        )

    def test_legacy_intent_requires_confirmation_before_upward_retry(self) -> None:
        verification = verify_final_output_size(
            self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000),
            280_000_000,
            retry_count=0,
        )

        self.assertEqual(verification.status, "under_target")
        self.assertFalse(verification.retry_allowed)
        self.assertIn("Choose a compression goal", verification.retry_reason or "")

    def test_final_output_retry_requires_a_bracket_with_an_intermediate_integer_crf(self) -> None:
        selected = {
            "crf": 34.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 1_000_000,
            "predicted_whole_episode_bytes": 5_000_000,
            "violates_source_cap": False,
        }
        verification = verify_final_output_size(
            self._ledger(target_bytes=5_000_000, source_size_bytes=20_000_000),
            5_400_000,
            retry_count=0,
        )
        cases = (
            (
                38.0,
                900_000,
                "no corrected target bracket",
                "final_retry_skipped_no_calibrated_bracket",
            ),
            (
                35.0,
                500_000,
                "no intermediate integer crf",
                "final_retry_skipped_interpolation_failure",
            ),
        )
        for bracket_crf, bracket_video_bytes, label, expected_reason in cases:
            with self.subTest(label=label):
                bracket = {
                    "crf": bracket_crf,
                    "metric": "VMAF",
                    "metric_target": 85.0,
                    "metric_score": 84.0,
                    "quality_floor_met": True,
                    "predicted_video_bytes": bracket_video_bytes,
                    "predicted_whole_episode_bytes": bracket_video_bytes + 4_000_000,
                    "violates_source_cap": False,
                }
                quality = QualitySearchResult(
                    crf=34.0,
                    metric="VMAF",
                    target=85.0,
                    score=86.0,
                    stdout="target-size-search",
                    target_size_trace={
                        "target": {
                            "total_target_bytes": 5_000_000,
                            "non_video_bytes": 4_000_000,
                            "sample_projection_tolerance_percent": 10.0,
                        },
                        "source_cap": {"video_cap_bytes": 10_000_000},
                        "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                        "candidates": [selected, bracket],
                        "selected_candidate": selected,
                    },
                )

                retry_quality = retry_quality_result_for_final_miss(
                    quality,
                    verification,
                    measure_candidate=lambda _crf: self.fail("Unsafe retries must not be measured"),
                )

                self.assertIsNone(retry_quality)
                retry_trace = quality.target_size_trace or {}
                self.assertEqual(retry_trace["status"], "needs_review")
                self.assertEqual(retry_trace["selection_reason"], expected_reason)
                self.assertEqual(retry_trace["final_retry_skip"]["status"], "skipped")
                self.assertEqual(retry_trace["final_retry_skip"]["reason"], expected_reason)
                self.assertIn(expected_reason, FINAL_RETRY_SKIP_REASONS)

    def test_final_output_retry_records_planning_skip_reasons(self) -> None:
        selected = {
            "crf": 34.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 1_000_000,
            "predicted_whole_episode_bytes": 5_000_000,
            "violates_source_cap": False,
        }
        bracket = {
            "crf": 38.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 84.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 500_000,
            "predicted_whole_episode_bytes": 4_500_000,
            "violates_source_cap": False,
        }
        verification = verify_final_output_size(
            self._ledger(target_bytes=5_000_000, source_size_bytes=20_000_000),
            5_400_000,
            retry_count=0,
        )

        def trace_for(
                *,
                selected_candidate: dict[str, Any] | None = None,
                candidates: list[dict[str, Any]] | None = None,
                source_cap_video_bytes: int = 10_000_000,
        ) -> dict[str, Any]:
            selected_value = dict(selected_candidate or selected)
            return {
                "status": "selected",
                "selection_reason": "nearest_target_candidate",
                "target": {
                    "total_target_bytes": 5_000_000,
                    "non_video_bytes": 4_000_000,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": source_cap_video_bytes},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "curve": {"shape": "monotonic"},
                "candidates": candidates or [selected_value, dict(bracket)],
                "selected_candidate": selected_value,
            }

        invalid_selected = dict(selected)
        invalid_selected.pop("crf")
        low_prediction_selected = {**selected, "predicted_video_bytes": 500_000}
        non_monotonic_trace = trace_for(candidates=[dict(selected)])
        non_monotonic_trace["curve"] = {"shape": "non_monotonic"}
        cases = (
            (
                non_monotonic_trace,
                "final_retry_skipped_non_monotonic_curve",
                lambda _crf: self.fail("Non-monotonic evidence must not be measured"),
            ),
            (
                trace_for(selected_candidate=invalid_selected, candidates=[invalid_selected, dict(bracket)]),
                "final_retry_skipped_invalid_trace_inputs",
                lambda _crf: self.fail("Invalid inputs must not be measured"),
            ),
            (
                trace_for(
                    selected_candidate=low_prediction_selected,
                    candidates=[low_prediction_selected, dict(bracket)],
                ),
                "final_retry_skipped_calibration_factor_out_of_bounds",
                lambda _crf: self.fail("Out-of-range calibration must not be measured"),
            ),
            (
                trace_for(candidates=[dict(selected)]),
                "final_retry_skipped_no_eligible_directional_candidate",
                lambda _crf: self.fail("Missing directional candidates must not be measured"),
            ),
            (
                trace_for(candidates=[dict(selected), {**bracket, "metric": "XPSNR"}]),
                "final_retry_skipped_no_eligible_directional_candidate",
                lambda _crf: self.fail("Metric-mismatched candidates must not be measured"),
            ),
            (
                trace_for(candidates=[dict(selected), {**bracket, "metric_score": float("nan")}]),
                "final_retry_skipped_no_eligible_directional_candidate",
                lambda _crf: self.fail("Candidates without finite quality must not be measured"),
            ),
            (
                trace_for(source_cap_video_bytes=600_000),
                "final_retry_skipped_all_candidates_over_source_cap",
                lambda _crf: self.fail("Source-cap violations must not be measured"),
            ),
            (
                trace_for(),
                "final_retry_skipped_measurement_unavailable",
                None,
            ),
        )
        for trace, expected_reason, measure_candidate in cases:
            with self.subTest(reason=expected_reason):
                quality = QualitySearchResult(
                    crf=34.0,
                    metric="VMAF",
                    target=85.0,
                    score=86.0,
                    stdout="target-size-search",
                    target_size_trace=trace,
                )

                retry_quality = retry_quality_result_for_final_miss(
                    quality,
                    verification,
                    measure_candidate=measure_candidate,
                )

                self.assertIsNone(retry_quality)
                retry_trace = quality.target_size_trace or {}
                self.assertEqual(retry_trace["status"], "needs_review")
                self.assertEqual(retry_trace["selection_reason"], expected_reason)
                self.assertEqual(retry_trace["final_retry_skip"]["reason"], expected_reason)
                self.assertEqual(retry_trace["final_retry_skip"]["previous_status"], "selected")
                self.assertEqual(
                    retry_trace["final_retry_skip"]["previous_selection_reason"],
                    "nearest_target_candidate",
                )
                self.assertIn(expected_reason, FINAL_RETRY_SKIP_REASONS)

    def test_final_output_retry_interpolation_respects_calibrated_source_cap(self) -> None:
        selected = {
            "crf": 30.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 800_000,
            "predicted_whole_episode_bytes": 900_000,
            "violates_source_cap": False,
        }
        bracket = {
            "crf": 36.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 82.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 500_000,
            "predicted_whole_episode_bytes": 600_000,
            "violates_source_cap": False,
        }
        quality = QualitySearchResult(
            crf=30.0,
            metric="VMAF",
            target=85.0,
            score=86.0,
            stdout="target-size-search",
            target_size_trace={
                "target": {
                    "total_target_bytes": 1_000_000,
                    "non_video_bytes": 100_000,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": 870_000},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "candidates": [selected, bracket],
                "selected_candidate": selected,
            },
        )
        verification = verify_final_output_size(
            self._ledger(target_bytes=1_000_000, source_size_bytes=2_000_000),
            1_100_000,
            retry_count=0,
        )
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            return SampleEncodeResult("VMAF", 84.0, 20.0, 30.0, 683_000, "measured")

        retry_quality = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
        )

        self.assertIsNotNone(retry_quality)
        assert retry_quality is not None
        self.assertEqual(measured_crfs, [32.0])
        self.assertEqual(retry_quality.crf, 32.0)
        self.assertLessEqual(
            retry_quality.target_size_trace["selected_candidate"]["calibrated_predicted_video_bytes"],
            870_000,
        )

    def test_final_output_retry_rejects_non_finite_quality_score(self) -> None:
        selected = {
            "crf": 30.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 1_000_000,
            "predicted_whole_episode_bytes": 5_000_000,
            "violates_source_cap": False,
        }
        bracket = {
            "crf": 34.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 82.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 200_000,
            "predicted_whole_episode_bytes": 4_200_000,
            "violates_source_cap": False,
        }
        quality = QualitySearchResult(
            crf=30.0,
            metric="VMAF",
            target=85.0,
            score=86.0,
            stdout="target-size-search",
            target_size_trace={
                "target": {
                    "total_target_bytes": 5_000_000,
                    "non_video_bytes": 4_000_000,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": 10_000_000},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "candidates": [selected, bracket],
                "selected_candidate": selected,
            },
        )
        verification = verify_final_output_size(
            self._ledger(target_bytes=5_000_000, source_size_bytes=20_000_000),
            5_400_000,
            retry_count=0,
        )

        retry_quality = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=lambda _crf: SampleEncodeResult(
                "VMAF", float("nan"), 20.0, 30.0, 800_000, "invalid score"
            ),
        )

        self.assertIsNone(retry_quality)
        self.assertEqual(
            quality.target_size_trace["selection_reason"],
            "final_retry_measurement_invalid_quality_score",
        )

    def test_search_rejects_mutated_transform_plan_identity(self) -> None:
        transform_plan = self._transform_plan()
        transform_plan["video_filter"] = "scale=-2:720:flags=lanczos"

        with self.assertRaises(TargetSizeSearchError) as context:
            search_target_size(
                Path("/tmp/source.mkv"),
                self._policy(),
                source_codec="h264",
                metric_name="vmaf",
                metric_target=85.0,
                min_metric_score=80.0,
                preset=4,
                pixel_format="yuv420p10le",
                sample_every="8m",
                sample_duration="20s",
                min_crf=18,
                max_crf=38,
                svt_params=[],
                video_filter=None,
                stream_budget_ledger=self._ledger(target_bytes=300_000_000, source_size_bytes=1_000_000_000),
                transform_plan=transform_plan,
                process_controller=None,
                host=None,
                quality_temp_dir=None,
                run_sample_encode=lambda *_args, **_kwargs: self.fail("invalid plans must fail before sampling"),
            )

        self.assertEqual(context.exception.status, "needs_review")
        self.assertEqual(context.exception.trace["selection_reason"], "transform_plan_identity_invalid")

    def test_seed_six_measured_secant_places_second_probe_at_crf_38(self) -> None:
        quality, verification = self._seed_six_retry_fixture()
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            if crf == 36.0:
                return SampleEncodeResult("VMAF", 96.923538, 20.0, 30.0, 33_381_617, "crf 36")
            self.assertEqual(crf, 38.0)
            return SampleEncodeResult("VMAF", 96.5, 20.0, 30.0, 28_000_000, "crf 38")

        retry = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
        )

        self.assertIsNotNone(retry)
        assert retry is not None
        retry_calibration = retry.target_size_trace["final_retry_calibration"]
        self.assertEqual(measured_crfs, [36.0, 38.0])
        self.assertEqual(retry.crf, 38.0)
        self.assertEqual(retry_calibration["measurement_count"], 2)
        self.assertEqual(
            [measurement["placement"] for measurement in retry_calibration["measurements"]],
            ["directional_seed", "measured_secant"],
        )
        self.assertLess(retry_calibration["measurements"][1]["log_video_bytes_per_crf"], 0.0)
        self.assertAlmostEqual(
            retry_calibration["measurements"][1]["placement_evidence"]["estimated_crf"],
            38.365851598146946,
        )
        self.assertEqual(retry.target_size_trace["retry_policy"]["max_final_retry_measurements"], 3)

    def test_seed_six_persisted_crf36_and_crf37_anchors_remain_over_target(self) -> None:
        target_size_bytes = 48_673_111
        non_video_bytes = 10_996_292
        calibration_factor = (60_204_063 - non_video_bytes) / 37_724_934
        crf36_total = round(33_381_617 * calibration_factor) + non_video_bytes
        crf37_total = round((42_582_703 - non_video_bytes) * calibration_factor) + non_video_bytes

        self.assertEqual(33_381_617 + non_video_bytes, 44_377_909)
        self.assertEqual(crf36_total, 54_538_713)
        self.assertEqual(crf37_total, 52_197_077)
        self.assertGreater(crf36_total, target_size_bytes)
        self.assertGreater(crf37_total, target_size_bytes)

    def test_seed_six_straddle_uses_only_strict_interior_third_probe(self) -> None:
        quality, verification = self._seed_six_retry_fixture()
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            samples = {
                36.0: (96.923538, 33_381_617),
                38.0: (96.0, 23_000_000),
                37.0: (96.5, 27_700_000),
            }
            score, predicted_video_bytes = samples[crf]
            return SampleEncodeResult("VMAF", score, 20.0, 30.0, predicted_video_bytes, f"crf {int(crf)}")

        retry = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
        )

        self.assertIsNotNone(retry)
        assert retry is not None
        measurements = retry.target_size_trace["final_retry_calibration"]["measurements"]
        self.assertEqual(measured_crfs, [36.0, 38.0, 37.0])
        self.assertEqual(retry.crf, 37.0)
        self.assertEqual([measurement["placement"] for measurement in measurements], [
            "directional_seed",
            "measured_secant",
            "bracket_interpolation",
        ])
        self.assertTrue(measurements[2]["placement_evidence"]["strictly_between_measured_probes"])
        self.assertEqual(retry.target_size_trace["retry_policy"]["max_final_retry_measurements"], 3)

    def test_same_side_measured_secant_fails_closed_without_third_probe(self) -> None:
        quality, verification = self._seed_six_retry_fixture()
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            if crf == 36.0:
                return SampleEncodeResult("VMAF", 96.923538, 20.0, 30.0, 33_381_617, "crf 36")
            self.assertEqual(crf, 38.0)
            return SampleEncodeResult("VMAF", 96.0, 20.0, 30.0, 31_000_000, "still over")

        retry = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
        )

        self.assertIsNone(retry)
        self.assertEqual(measured_crfs, [36.0, 38.0])
        self.assertEqual(
            quality.target_size_trace["final_retry_calibration"]["measurement_count"],
            2,
        )
        self.assertEqual(
            quality.target_size_trace["final_retry_calibration"]["measurements"][-1]["size_status"],
            "over_target",
        )

    def test_second_probe_rejection_does_not_attempt_third_probe(self) -> None:
        for rejection_kind in ("quality", "metric"):
            with self.subTest(rejection_kind=rejection_kind):
                quality, verification = self._seed_six_retry_fixture()
                measured_crfs: list[float] = []

                def measure_candidate(crf: float) -> SampleEncodeResult:
                    measured_crfs.append(crf)
                    if crf == 36.0:
                        return SampleEncodeResult("VMAF", 96.923538, 20.0, 30.0, 33_381_617, "crf 36")
                    metric = "XPSNR" if rejection_kind == "metric" else "VMAF"
                    score = 79.0 if rejection_kind == "quality" else 96.0
                    return SampleEncodeResult(metric, score, 20.0, 30.0, 23_000_000, "rejected crf 38")

                retry = retry_quality_result_for_final_miss(
                    quality,
                    verification,
                    measure_candidate=measure_candidate,
                )

                self.assertIsNone(retry)
                self.assertEqual(measured_crfs, [36.0, 38.0])
                expected_reason = (
                    "final_retry_measurement_below_quality_floor"
                    if rejection_kind == "quality"
                    else "final_retry_measurement_metric_mismatch"
                )
                self.assertEqual(quality.target_size_trace["selection_reason"], expected_reason)

    def test_straddle_rejects_non_monotonic_evidence_without_third_probe(self) -> None:
        quality, verification = self._seed_six_retry_fixture()
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            if crf == 36.0:
                return SampleEncodeResult("VMAF", 96.923538, 20.0, 30.0, 33_381_617, "crf 36")
            return SampleEncodeResult("VMAF", 96.0, 20.0, 30.0, 23_000_000, "crf 38")

        def curve_shape(candidates: list[dict[str, Any]]) -> str:
            measurement_count = sum(
                candidate.get("role") == "final_retry_measurement"
                for candidate in candidates
            )
            return "non_monotonic" if measurement_count >= 2 else "monotonic"

        with patch("mediaforce.tuning.target_size_search._payload_curve_shape", side_effect=curve_shape):
            retry = retry_quality_result_for_final_miss(
                quality,
                verification,
                measure_candidate=measure_candidate,
            )

        self.assertIsNone(retry)
        self.assertEqual(measured_crfs, [36.0, 38.0])

    def test_straddle_requires_an_interior_integer(self) -> None:
        first_probe = {
            "crf": 36.0,
            "calibrated_predicted_video_bytes": 43_542_421,
            "calibrated_predicted_whole_episode_bytes": 54_538_713,
        }
        second_probe = {
            "crf": 37.0,
            "calibrated_predicted_video_bytes": 30_000_000,
            "calibrated_predicted_whole_episode_bytes": 40_996_292,
        }

        retry_crf = _straddle_interpolation_probe_crf(
            verification_status="over_target",
            first_probe_candidate=first_probe,
            second_probe_candidate=second_probe,
            target_size_bytes=48_673_111,
            target_video_bytes=37_676_819,
            non_video_bytes=10_996_292,
            lower_bound_bytes=46_239_455,
            upper_bound_bytes=51_106_767,
            source_cap_video_bytes=195_898_925,
            crf_bounds={"min_crf": 18, "max_crf": 38},
            measured_crfs={34, 36, 37},
            window_min_crf=36,
            window_max_crf=38,
        )

        self.assertIsNone(retry_crf)

    def test_under_target_measured_secant_mirrors_direction(self) -> None:
        quality, verification = self._under_target_retry_fixture()
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            if crf == 30.0:
                return SampleEncodeResult("VMAF", 87.0, 20.0, 30.0, 800_000, "crf 30")
            self.assertEqual(crf, 24.0)
            return SampleEncodeResult("VMAF", 88.0, 20.0, 30.0, 1_200_000, "crf 24")

        retry = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
            compression_intent=CompressionIntentV1("balanced", "operator", True),
        )

        self.assertIsNotNone(retry)
        assert retry is not None
        self.assertEqual(measured_crfs, [30.0, 24.0])
        self.assertEqual(retry.crf, 24.0)
        self.assertEqual(
            [measurement["placement"] for measurement in retry.target_size_trace["final_retry_calibration"]["measurements"]],
            ["directional_seed", "measured_secant"],
        )

    def test_under_target_second_probe_cap_rejection_stops_measurements(self) -> None:
        quality, verification = self._under_target_retry_fixture(source_cap_video_bytes=900_000)
        measured_crfs: list[float] = []

        def measure_candidate(crf: float) -> SampleEncodeResult:
            measured_crfs.append(crf)
            if crf == 30.0:
                return SampleEncodeResult("VMAF", 87.0, 20.0, 30.0, 800_000, "crf 30")
            self.assertEqual(crf, 24.0)
            return SampleEncodeResult("VMAF", 88.0, 20.0, 30.0, 1_200_000, "cap rejected")

        retry = retry_quality_result_for_final_miss(
            quality,
            verification,
            measure_candidate=measure_candidate,
            compression_intent=CompressionIntentV1("balanced", "operator", True),
        )

        self.assertIsNone(retry)
        self.assertEqual(measured_crfs, [30.0, 24.0])
        self.assertEqual(
            quality.target_size_trace["selection_reason"],
            "final_retry_measurement_exceeds_source_cap",
        )

    def _seed_six_retry_fixture(
            self,
            *,
            source_cap_video_bytes: int = 195_898_925,
    ) -> tuple[QualitySearchResult, FinalSizeVerification]:
        selected = {
            "attempt": 1,
            "role": "target_seed",
            "crf": 34.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 97.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 37_724_934,
            "predicted_whole_episode_bytes": 48_721_226,
            "violates_source_cap": False,
        }
        quality = QualitySearchResult(
            crf=34.0,
            metric="VMAF",
            target=85.0,
            score=97.0,
            stdout="target-size-search",
            target_size_trace={
                "schema_version": 1,
                "status": "selected",
                "selection_reason": "candidate_inside_sample_projection_band",
                "target": {
                    "total_target_bytes": 48_673_111,
                    "non_video_bytes": 10_996_292,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": source_cap_video_bytes},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "crf_bounds": {"min_crf": 18, "max_crf": 38},
                "curve": {"shape": "monotonic", "candidate_count": 1, "max_candidates": 6},
                "candidate_count": 1,
                "candidates": [selected],
                "selected_candidate": selected,
            },
        )
        verification = FinalSizeVerification(
            status="over_target",
            target_size_bytes=48_673_111,
            lower_bound_bytes=46_239_455,
            upper_bound_bytes=51_106_767,
            actual_output_bytes=60_204_063,
            tolerance_percent=5.0,
            retry_allowed=True,
            retry_reason="A bounded measured retry is allowed for this final-size miss.",
        )
        return quality, verification

    def _under_target_retry_fixture(
            self,
            *,
            source_cap_video_bytes: int = 2_000_000,
    ) -> tuple[QualitySearchResult, FinalSizeVerification]:
        selected = {
            "crf": 34.0,
            "metric": "VMAF",
            "metric_target": 85.0,
            "metric_score": 86.0,
            "quality_floor_met": True,
            "predicted_video_bytes": 700_000,
            "predicted_whole_episode_bytes": 4_700_000,
            "violates_source_cap": False,
        }
        quality = QualitySearchResult(
            crf=34.0,
            metric="VMAF",
            target=85.0,
            score=86.0,
            stdout="target-size-search",
            target_size_trace={
                "status": "selected",
                "target": {
                    "total_target_bytes": 5_000_000,
                    "non_video_bytes": 4_000_000,
                    "sample_projection_tolerance_percent": 10.0,
                },
                "source_cap": {"video_cap_bytes": source_cap_video_bytes},
                "quality_floor": {"metric": "VMAF", "target": 85.0, "minimum": 80.0},
                "crf_bounds": {"min_crf": 18, "max_crf": 38},
                "curve": {"shape": "monotonic"},
                "candidates": [selected],
                "selected_candidate": selected,
            },
        )
        verification = FinalSizeVerification(
            status="under_target",
            target_size_bytes=5_000_000,
            lower_bound_bytes=4_750_000,
            upper_bound_bytes=5_250_000,
            actual_output_bytes=4_600_000,
            tolerance_percent=5.0,
            retry_allowed=True,
            retry_reason="A bounded measured retry is allowed for this final-size miss.",
        )
        return quality, verification

    def _ledger(
            self,
            *,
            target_bytes: int,
            source_size_bytes: int,
            max_encoded_percent: int = 80,
            final_tolerance_percent: float = 5.0,
    ) -> StreamBudgetLedger:
        item = {
            "library_item_id": 7,
            "rel_path": "tv/show/episode.mkv",
            "source_fingerprint": "fingerprint-7",
            "source_size_bytes": source_size_bytes,
            "video_bitrate": 8_000_000,
            "duration_seconds": 3600.0,
            "output_container": "mkv",
            "resolved_policy": self._policy(max_encoded_percent=max_encoded_percent),
            "audio_summary": [],
            "subtitle_summary": [],
            "attachment_summary": [],
        }
        size_goal = SizeGoalIntent(
            mode="absolute",
            value_bytes=target_bytes,
            reference_runtime_seconds=None,
            sample_projection_tolerance_percent=10.0,
            final_output_tolerance_percent=final_tolerance_percent,
            source="test",
        ).resolve(3600.0)
        return resolve_stream_budget_ledger(item, resolved_size_goal=size_goal, prefer_persisted=False)

    @staticmethod
    def _policy(*, max_encoded_percent: int = 80) -> dict[str, object]:
        return {
            "video": {
                "encoder": "libsvtav1",
                "pixel_format": "yuv420p10le",
                "preset": 4,
                "quality_metric": "vmaf",
                "target_vmaf": 85.0,
                "min_target_vmaf": 80.0,
                "target_xpsnr": 39.0,
                "min_target_xpsnr": 35.0,
                "sample_every": "8m",
                "sample_duration": "20s",
                "min_crf": 18,
                "max_crf": 38,
                "max_encoded_percent": max_encoded_percent,
                "default_grain": 0,
                "grain_denoise": 0,
            },
            "audio": {},
            "subtitle": {},
        }

    @staticmethod
    def _transform_plan(*, video_filter: str | None = None) -> dict[str, Any]:
        return build_target_size_transform_plan(
            cadence_evidence_id="ev1_cadence",
            cadence_class="progressive",
            cadence_transform="none",
            video_filter=video_filter,
        )


if __name__ == "__main__":
    unittest.main()
