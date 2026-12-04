import argparse
from dataclasses import asdict, replace
import json
from pathlib import Path
from typing import Any, Sequence

from mediaforce.core.config import (
    MediaforceConfig,
    load_config,
    migrate_config_state,
)
from mediaforce.core.db import open_db, open_readonly_db
from mediaforce.ops.runtime_install import bundled_app_path
from mediaforce.core.process_control import ScheduleWindowClosedError
from mediaforce.library.evidence_acquisition import load_fingerprint_acquisition_items, \
    replay_representative_dimensions
from mediaforce.library.evidence_queue import DEFAULT_EVIDENCE_BATCH_LIMIT, EvidenceQueueConflict, \
    cancel_evidence_queue, evidence_queue_summary, pause_evidence_queue, resume_evidence_queue, \
    start_evidence_work
from mediaforce.library.content_kinds import season_kind_report
from mediaforce.library.evidence_state import EVIDENCE_KINDS
from mediaforce.library.evidence_worker import default_evidence_worker_deps, run_evidence_queue_until_blocked
from mediaforce.library.source_evidence_backfill import restore_published_source_evidence
from mediaforce.library.scanner import scan_library
from mediaforce.library.staged_integrity import staged_integrity_report
from mediaforce.library.metadata_sync import sync_external_metadata
from mediaforce.state_cleanup import purge_transient_artifacts
from mediaforce.tuning.quality_acceptance import format_quality_acceptance_report, load_quality_acceptance_report
from mediaforce.tuning.content_intent_backfill import backfill_content_intent_approvals
from mediaforce.tuning.target_defaults import load_target_default_report
from mediaforce.tuning.production_outcomes import load_target_production_report
from mediaforce.web.runtime.folder_state import state_slug
from mediaforce.web.runtime.production_approval import effective_production_approval
from mediaforce.web.runtime_lock import (
    MediaforceRuntimeBusyError,
    exclusive_mediaforce_runtime_lock,
    reserve_mediaforce_database_identity,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Mediaforce maintenance, evidence and report commands")
    parser.add_argument("--config", type=Path, help="Path to the TOML config file")

    subparsers = parser.add_subparsers(dest="command", required=True)

    service_parser = subparsers.add_parser("service", help="Manage the local macOS mediaforce-web login item")
    if bundled_app_path() is not None:
        service_parser.add_argument("--credentials", type=Path, help="Read credentials from this existing file")
    service_actions = service_parser.add_subparsers(dest="service_action", required=True)
    for action in ("install", "enable", "disable", "restart", "status", "uninstall"):
        service_actions.add_parser(action)
    if bundled_app_path() is not None:
        update_parser = service_actions.add_parser("update", help="This app's update steps around Sparkle")
        update_parser.add_argument("step", choices=("reconcile", "prepare", "cancel", "rollback"))
        update_parser.add_argument("--build", help="The exact build Sparkle offers")
    service_logs_parser = service_actions.add_parser("logs", help="Show the login item's durable logs")
    service_logs_parser.add_argument("-f", "--follow", action="store_true", help="Follow new log output")
    service_logs_parser.add_argument("--stderr", action="store_true", help="Show the stderr log")
    service_logs_parser.add_argument("--lines", type=int, default=80, help="Number of existing lines to show")

    scan_parser = subparsers.add_parser("scan", help="Scan source roots into SQLite state")
    scan_parser.add_argument("--prefix", action="append", default=[],
                             help="Restrict scan to rel-path prefixes such as tv/Futurama")
    scan_parser.add_argument("--limit", type=int, help="Only scan the first N matching files")

    evidence_parser = subparsers.add_parser(
        "evidence",
        help="Manage explicit bounded cadence and fingerprint evidence work",
    )
    evidence_actions = evidence_parser.add_subparsers(dest="evidence_action", required=True)
    evidence_start_parser = evidence_actions.add_parser(
        "start",
        help="Create a paused evidence batch for one item, folder, or root",
    )
    evidence_start_parser.add_argument("prefix", help="Explicit scope such as tv/Show/Season 1 or movies")
    evidence_start_parser.add_argument(
        "--kind",
        action="append",
        choices=EVIDENCE_KINDS,
        default=[],
        help="Evidence kind to include; defaults to cadence and fingerprint",
    )
    evidence_start_parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_EVIDENCE_BATCH_LIMIT,
        help=f"Maximum per-kind work units to queue (default: {DEFAULT_EVIDENCE_BATCH_LIMIT})",
    )
    evidence_actions.add_parser("status", help="Show the current evidence batch")
    evidence_actions.add_parser("pause", help="Prevent new evidence claims")
    evidence_actions.add_parser("resume", help="Allow claims from the paused evidence batch")
    evidence_actions.add_parser("cancel", help="Cancel queued work and stop the active managed process")
    evidence_replay_parser = evidence_actions.add_parser(
        "replay",
        help="Compare representative dimensions from stored evidence without reading media",
    )
    evidence_replay_parser.add_argument(
        "prefix",
        help="Explicit scope such as tv/Show/Season 1 or movies/Title (Year)",
    )
    evidence_run_parser = evidence_actions.add_parser(
        "run",
        help="Run a bounded foreground worker pass and exit",
    )
    evidence_restore_parser = evidence_actions.add_parser(
        "restore-source", help="Recover advisory original traits from historical run plans (dry-run by default)",
    )
    evidence_restore_parser.add_argument("--apply", action="store_true", help="Append qualifying historical-probable evidence")
    original_parser = evidence_actions.add_parser("register-original", help="Prepare an exact file list for approval in the Mac app")
    original_parser.add_argument("items", type=int, nargs="+", help="Library item IDs, each named explicitly")
    original_parser.add_argument("--assertion", required=True, help="Why these are independently acquired originals")
    original_parser.add_argument("--codec-override", action="append", default=[], metavar="ITEM=REASON",
                                 help="A separate named exception for one item's codec or encoder match")
    evidence_run_parser.add_argument(
        "--max-items",
        type=int,
        default=1,
        help="Maximum work units to process before exiting (default: 1)",
    )
    evidence_run_parser.add_argument(
        "--max-seconds",
        type=float,
        help="Stop claiming new work after this foreground time budget",
    )

    staged_integrity_parser = subparsers.add_parser(
        "staged-integrity",
        help="Read-only bounded staged-output integrity report for one explicit scope",
    )
    staged_integrity_parser.add_argument("prefix", help="Explicit scope such as tv/Show/Season 1")
    staged_integrity_parser.add_argument("--details", action="store_true", help="Discover bounded untracked and temporary outputs")
    staged_integrity_parser.add_argument("--offset", type=int, default=0, help="Detail record offset")
    staged_integrity_parser.add_argument("--limit", type=int, default=50, help="Detail record page size")
    staged_integrity_parser.add_argument("--json", action="store_true", dest="json_output", help="Print JSON")

    quality_memory_parser = subparsers.add_parser(
        "quality-memory",
        help="Report quality-memory acceptance evidence from SQLite state",
    )
    quality_memory_parser.add_argument("--prefix", help="Restrict evidence to one rel-path prefix")
    quality_memory_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Print the stable JSON report",
    )

    subparsers.add_parser(
        "content-kinds",
        help="Report waiting seasons grouped into kinds of content by their originals' measured traits, as JSON",
    )

    target_defaults_parser = subparsers.add_parser(
        "target-defaults",
        help="Report review-only target-size proposals from stored visual boundaries as JSON",
    )
    target_defaults_parser.add_argument("observation_id", help="Current visual boundary observation ID to use as context")
    production_evidence_parser = subparsers.add_parser(
        "target-production-evidence", help="Report linked production outcome eligibility without changing defaults",
    )
    production_evidence_parser.add_argument("observation_id", help="Visual boundary observation ID")
    backfill_parser = subparsers.add_parser(
        "backfill-approval-boundaries",
        help="Record approvals missing from the learning tables, rebuilt from saved approval files",
    )
    backfill_parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the rows; without it, only report what would be recorded",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "service":
        from mediaforce.ops.login_item import run_login_item_command

        bundle = bundled_app_path()
        if bundle is not None and args.service_action == "update":
            from mediaforce.ops.controller_deploy import run_update_step

            return run_update_step(str(args.step), bundle, args.build)
        if bundle is not None:
            return run_login_item_command(
                str(args.service_action), project_root=bundle,
                config_path=args.config.expanduser().resolve() if args.config is not None else None,
                credentials_path=args.credentials.expanduser().resolve() if args.credentials is not None else None,
                follow=bool(getattr(args, "follow", False)),
                stderr=bool(getattr(args, "stderr", False)), lines=int(getattr(args, "lines", 80)),
            )
        return run_login_item_command(
            str(args.service_action),
            project_root=Path(__file__).resolve().parents[1],
            follow=bool(getattr(args, "follow", False)),
            stderr=bool(getattr(args, "stderr", False)),
            lines=int(getattr(args, "lines", 80)),
        )
    try:
        return _main(args, load_config(args.config))
    except ScheduleWindowClosedError as exc:
        print(f"Mediaforce is waiting: {exc}")
        return 2


def _main(
        args: argparse.Namespace,
        config: MediaforceConfig,
) -> int:
    if args.command == "evidence" and args.evidence_action == "restore-source" and not args.apply:
        with open_readonly_db(config.paths.db_path) as connection:
            stats = restore_published_source_evidence(connection)
        print(json.dumps({"applied": False, **stats.to_payload()}, sort_keys=True))
        return 0
    if args.command == "target-production-evidence":
        with open_readonly_db(config.paths.db_path) as connection:
            payload = load_target_production_report(connection, observation_id=args.observation_id)
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if args.command == "backfill-approval-boundaries" and not args.apply:
        with open_readonly_db(config.paths.db_path) as connection:
            backfill = backfill_content_intent_approvals(
                connection, config.paths.web_state_dir, apply=False,
            )
        print(json.dumps(backfill.to_payload(), indent=2, sort_keys=True))
        return 0
    if args.command == "content-kinds":
        with open_readonly_db(config.paths.db_path) as connection:
            payload = season_kind_report(
                connection,
                library_types=config.library_type_map,
                folder_approved=lambda prefix: _current_folder_approval(config, prefix),
                measurement_roots=config.source_root_map,
            )
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if args.command == "target-defaults":
        try:
            with open_readonly_db(config.paths.db_path) as connection:
                report = load_target_default_report(connection, observation_id=args.observation_id)
        except ValueError as exc:
            print(json.dumps({"error": str(exc)}, sort_keys=True))
            return 2
        print(json.dumps(report.to_payload(), indent=2, sort_keys=True))
        return 0
    if args.command == "quality-memory":
        with open_readonly_db(config.paths.db_path) as connection:
            report = load_quality_acceptance_report(
                connection,
                library_types=config.library_type_map,
                prefix=args.prefix,
            )
        if args.json_output:
            print(json.dumps(report.to_payload(), indent=2, sort_keys=True))
        else:
            print(format_quality_acceptance_report(report))
        return 0
    if args.command == "staged-integrity":
        with open_readonly_db(config.paths.db_path) as connection:
            report = staged_integrity_report(
                connection,
                config,
                args.prefix,
                discover=bool(args.details),
            )
        payload = report.detail_payload(offset=args.offset, limit=args.limit)
        if args.json_output:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            _print_staged_integrity_report(payload)
        return 0

    try:
        with exclusive_mediaforce_runtime_lock(
            config,
            owner_payload={
                "purpose": "mediaforce-cli",
                "command": str(args.command),
            },
        ):
            return _run_locked_command(args, config)
    except MediaforceRuntimeBusyError as exc:
        print(f"Mediaforce command blocked: {exc}")
        return 2


def _run_locked_command(
        args: argparse.Namespace,
        config: MediaforceConfig,
) -> int:
    migrate_config_state(config)
    reserve_mediaforce_database_identity(
        config,
        create_if_missing=True,
    )
    purge_transient_artifacts(config)

    if args.command == "evidence":
        return _run_evidence_command(config, args)

    with open_db(config.paths.db_path) as connection:
        if args.command == "backfill-approval-boundaries":
            backfill = backfill_content_intent_approvals(
                connection, config.paths.web_state_dir, apply=True,
            )
            print(json.dumps(backfill.to_payload(), indent=2, sort_keys=True))
            return 0

        if args.command == "scan":
            stats = scan_library(connection, config, prefixes=args.prefix or None, limit=args.limit)
            metadata_status = None
            if not args.prefix and args.limit is None:
                metadata_status = sync_external_metadata(connection, config).status
            print(
                f"scan_id={stats.scan_id} discovered={stats.discovered} reprobed={stats.reprobed} "
                f"unchanged={stats.unchanged} missing={stats.missing} total_seen={stats.total_seen}"
                f"{f' metadata={metadata_status}' if metadata_status else ''}"
            )
            return 0

    return 1


def _schedule_aware_evidence_host_rows(config: MediaforceConfig) -> list[dict[str, Any]]:
    from mediaforce.web.app import evidence_host_rows
    from mediaforce.web.runtime.host_status import current_host_statuses

    return evidence_host_rows(config, collect_statuses=current_host_statuses)


def _run_evidence_command(config: MediaforceConfig, args: argparse.Namespace) -> int:
    action = str(args.evidence_action)
    try:
        if action == "register-original":
            from mediaforce.library.original_problems import original_problem_reason
            from mediaforce.library.original_registration import build_original_preview

            overrides = {}
            for value in args.codec_override:
                try:
                    identifier, reason = value.split("=", 1)
                    item = int(identifier)
                except ValueError as error:
                    raise ValueError("Give each format exception as a file number followed by = and its reason") from error
                if item in overrides:
                    raise ValueError("Name each item's exception once")
                overrides[item] = reason
            try:
                summary = build_original_preview(config, args.items, assertion=args.assertion, overrides=overrides)
            except Exception as error:
                print(f"Evidence command blocked: {original_problem_reason(error)}")
                return 2
        elif action == "restore-source":
            with open_db(config.paths.db_path) as connection:
                stats = restore_published_source_evidence(connection, apply=True)
            summary = {"applied": True, **stats.to_payload()}
        elif action == "run":
            summary = run_evidence_queue_until_blocked(
                config_path=config.paths.config_path,
                config=config,
                deps=replace(default_evidence_worker_deps(), evidence_host_rows=_schedule_aware_evidence_host_rows),
                max_work_items=args.max_items,
                max_seconds=args.max_seconds,
            )
        else:
            with open_db(config.paths.db_path) as connection:
                if action == "start":
                    summary = start_evidence_work(
                        connection,
                        config,
                        args.prefix,
                        evidence_kinds=args.kind or None,
                        limit=args.limit,
                    )
                elif action == "status":
                    summary = evidence_queue_summary(connection)
                elif action == "pause":
                    summary = pause_evidence_queue(connection)
                elif action == "resume":
                    summary = resume_evidence_queue(connection)
                elif action == "cancel":
                    summary = cancel_evidence_queue(connection)
                elif action == "replay":
                    scope, items, measured_source_ids = load_fingerprint_acquisition_items(
                        connection,
                        config,
                        args.prefix,
                    )
                    if not items:
                        raise ValueError(f"No representative candidates were found for {args.prefix!r}.")
                    report = replay_representative_dimensions(
                        items,
                        prefix=scope.prefix,
                        policy=config.resolve_policy(scope.prefix),
                        measured_source_ids=measured_source_ids,
                    )
                    summary = {
                        "scope": scope.to_payload(),
                        "candidate_count": len(items),
                        "measured_fingerprint_count": len(measured_source_ids),
                        "report": asdict(report),
                    }
                else:
                    raise ValueError(f"Unsupported evidence action: {action}")
    except (EvidenceQueueConflict, ValueError) as exc:
        print(f"Evidence command blocked: {exc}")
        return 2
    print(json.dumps(summary, separators=(",", ":"), sort_keys=True))
    return 2 if action == "run" and summary.get("status") == "completed_with_errors" else 0


def _print_staged_integrity_report(payload: dict[str, Any]) -> None:
    counts = dict(payload.get("counts") or {})
    count_text = ", ".join(f"{key}={value}" for key, value in sorted(counts.items())) or "no records"
    print(f"Staged integrity: {count_text}")
    discovery = dict(payload.get("discovery") or {})
    if not discovery.get("requested"):
        print("Filesystem discovery was not performed; pass --details to inspect untracked and temporary files.")
    if payload.get("database_truncated") or discovery.get("truncated"):
        print("Report is bounded; inspect a narrower scope before acting on incomplete results.")
    records = list(payload.get("records") or [])
    total_records = sum(int(value or 0) for value in counts.values())
    offset = max(0, int(payload.get("offset") or 0))
    if records:
        print(
            f"Showing records {offset + 1}-{offset + len(records)} of {total_records}."
            + (f" Next offset: {payload['next_offset']}." if payload.get("next_offset") is not None else "")
        )
    for record in records:
        if not isinstance(record, dict):
            continue
        target = str(record.get("rel_path") or record.get("staging_path") or "unknown")
        print(f"  {record.get('disposition')}: {target} -> {record.get('next_action')}")


def _current_folder_approval(config: MediaforceConfig, prefix: str) -> bool:
    """A folder approval production can still run under; a stale one leaves the season waiting."""
    approval = effective_production_approval(config, prefix, _saved_approval)
    return approval is not None and approval.current


def _saved_approval(config: MediaforceConfig, prefix: str) -> dict[str, Any] | None:
    """A folder's saved sample file as written, without the web page's clip and proposal checks."""
    path = config.paths.web_state_dir / f"{state_slug(prefix)}.json"
    if not path.exists():
        return None
    payload = json.loads(path.read_text())
    return payload if isinstance(payload, dict) else None


