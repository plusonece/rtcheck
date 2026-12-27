"""Command-line entry point for RTCheck."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from rtcheck import __version__
from rtcheck.build_info import format_runtime_version
from rtcheck.config import (
    ConfigOverrides,
    ConfigError,
    EffectiveConfig,
    ResolvedConfig,
    load_effective_config,
)
from rtcheck.coordinator import WorkerClient, WorkerProtocolError
from rtcheck.discovery import create_scan_plan
from rtcheck.policy import apply_policy
from rtcheck.report import render_config_error_json, render_json, render_text
from rtcheck.result import FileFailure, FileStatus, RunError, ScanReport, ScanResult
from rtcheck.runtime_env import locate_java_home


@dataclass(frozen=True)
class CLIRequest:
    paths: tuple[str, ...]
    output_format: str
    invocation_directory: Path
    workspace: Path
    config_source: Path | None
    config: EffectiveConfig


def build_parser() -> argparse.ArgumentParser:
    """Build the parser without importing the analysis engine."""
    parser = argparse.ArgumentParser(
        prog="rtcheck",
        description="Check data contracts across shell pipelines.",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="show the RTCheck and engine versions",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json", "github"),
        default="text",
        help="choose the diagnostic output format",
    )
    parser.add_argument("--fail-on", choices=("none", "error", "warning"))
    coverage_group = parser.add_mutually_exclusive_group()
    coverage_group.add_argument(
        "--fail-on-incomplete",
        dest="fail_on_incomplete",
        action="store_true",
        help="fail if any pipeline is only partially checked",
    )
    coverage_group.add_argument(
        "--no-fail-on-incomplete",
        dest="fail_on_incomplete",
        action="store_false",
        help="allow partial analysis to finish without a coverage failure",
    )
    parser.set_defaults(fail_on_incomplete=None)
    parser.add_argument(
        "--require-checked-pipeline",
        action="store_true",
        help="require at least one fully checked pipeline",
    )
    parser.add_argument(
        "--timeout",
        dest="timeout_seconds",
        type=positive_integer,
        metavar="SECONDS",
        help="set the per-file analysis deadline",
    )
    parser.add_argument(
        "--scan-timeout",
        dest="scan_timeout_seconds",
        type=positive_integer,
        metavar="SECONDS",
        help="set the total scan deadline",
    )
    parser.add_argument(
        "--concretize",
        action="store_true",
        help="allow bounded file concretization for a manual scan",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        metavar="PATH",
        help="shell scripts or directories to scan",
    )
    return parser


def parse_arguments(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments without loading configuration or the RT engine."""
    return build_parser().parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command-line interface and return its process status."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.version:
        print(format_runtime_version(__version__))
        return 0

    if not args.paths:
        parser.print_usage(sys.stderr)
        print("rtcheck: provide a shell script or directory", file=sys.stderr)
        return 2

    try:
        request = create_request(args, Path.cwd())
    except ConfigError as error:
        if args.format == "json":
            print(render_config_error_json(str(error)), end="")
        else:
            print(f"rtcheck: config_error: {error}", file=sys.stderr)
        return 2

    if request.output_format == "github":
        print(
            "rtcheck: GitHub annotation output is not available in this build",
            file=sys.stderr,
        )
        return 2

    report = execute_request(request)
    report, exit_code = apply_policy(report, request.config)
    if request.output_format == "json":
        print(
            render_json(
                report,
                request.config,
                request.workspace,
                request.config_source,
                exit_code,
            ),
            end="",
        )
    else:
        print(render_text(report, request.config, exit_code), end="")
    return exit_code


def positive_integer(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def create_request(args: argparse.Namespace, invocation_directory: Path) -> CLIRequest:
    invocation = invocation_directory.resolve()
    overrides = ConfigOverrides(
        fail_on=args.fail_on,
        fail_on_incomplete=args.fail_on_incomplete,
        timeout_seconds=args.timeout_seconds,
        scan_timeout_seconds=args.scan_timeout_seconds,
        require_checked_pipeline=args.require_checked_pipeline,
        concretize=args.concretize,
    )
    resolved = load_effective_config(invocation, overrides)
    return CLIRequest(
        paths=tuple(args.paths),
        output_format=args.format,
        invocation_directory=invocation,
        workspace=resolved.workspace,
        config_source=resolved.source,
        config=resolved.effective,
    )


def execute_request(request: CLIRequest) -> ScanReport:
    if request.config.concretize:
        return ScanReport(
            files=(),
            run_errors=(
                RunError(
                    code="unsupported_option",
                    message="bounded file concretization is not available yet",
                ),
            ),
        )

    resolved_config = ResolvedConfig(
        workspace=request.workspace,
        source=request.config_source,
        effective=request.config,
    )
    plan = create_scan_plan(
        request.paths,
        request.invocation_directory,
        resolved_config,
    )
    results: list[ScanResult] = []
    run_errors = list(plan.run_errors)

    if plan.paths:
        try:
            java_home = locate_java_home()
            worker = WorkerClient(java_home)
        except (OSError, ValueError, WorkerProtocolError) as error:
            message = str(error)
            run_errors.append(
                RunError(code="worker_unavailable", message=message)
            )
            results.extend(
                _failed_result(path, plan.workspace, "worker_unavailable", message)
                for path in plan.paths
            )
        else:
            with worker:
                for index, path in enumerate(plan.paths):
                    try:
                        results.append(
                            worker.scan(
                                path,
                                plan.workspace,
                                engine_options={"concretize": False},
                            )
                        )
                    except WorkerProtocolError as error:
                        message = str(error)
                        run_errors.append(
                            RunError(code="worker_unavailable", message=message)
                        )
                        results.append(
                            _failed_result(path, plan.workspace, "worker_crash", message)
                        )
                        results.extend(
                            _failed_result(
                                pending_path,
                                plan.workspace,
                                "worker_unavailable",
                                "worker stopped before this file was scanned",
                            )
                            for pending_path in plan.paths[index + 1 :]
                        )
                        break
            for line in worker.stderr_lines:
                print(line, file=sys.stderr)

    return ScanReport(
        files=tuple(results),
        excluded_count=plan.excluded_count,
        run_errors=tuple(run_errors),
    )


def _failed_result(path: Path, workspace: Path, code: str, message: str) -> ScanResult:
    resolved_path = path.resolve()
    try:
        display_path = resolved_path.relative_to(workspace).as_posix()
    except ValueError:
        display_path = resolved_path.as_posix()
    return ScanResult(
        path=display_path,
        status=FileStatus.FAILED,
        pipelines_found=None,
        pipelines_checked=None,
        failure=FileFailure(code=code, message=message),
    )
