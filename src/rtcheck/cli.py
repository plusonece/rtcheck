"""Command-line entry point for RTCheck."""

from __future__ import annotations

import argparse
import os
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
from rtcheck.coordinator import ScanExecution, run_scan_plan
from rtcheck.discovery import create_scan_plan
from rtcheck.policy import apply_policy
from rtcheck.report import render_config_error_json, render_json, render_text
from rtcheck.result import RunError, ScanReport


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
    try:
        args = parser.parse_args(argv)
    except BrokenPipeError:
        return 2

    if args.version:
        return 0 if _write_output(format_runtime_version(__version__) + "\n") else 2

    if not args.paths:
        parser.print_usage(sys.stderr)
        print("rtcheck: provide a shell script or directory", file=sys.stderr)
        return 2

    try:
        request = create_request(args, Path.cwd())
    except ConfigError as error:
        if args.format == "json":
            _write_output(render_config_error_json(str(error)))
        else:
            print(f"rtcheck: config_error: {error}", file=sys.stderr)
        return 2

    if request.output_format == "github":
        print(
            "rtcheck: GitHub annotation output is not available in this build",
            file=sys.stderr,
        )
        return 2

    execution = execute_request(request)
    report, exit_code = apply_policy(execution.report, request.config)
    if execution.exit_code_override is not None:
        exit_code = execution.exit_code_override
    for line in execution.worker_stderr:
        print(line, file=sys.stderr)
    if execution.worker_stderr_truncated:
        print("rtcheck: worker stderr capture was truncated", file=sys.stderr)
    if request.output_format == "json":
        written = _write_output(
            render_json(
                report,
                request.config,
                request.workspace,
                request.config_source,
                exit_code,
            )
        )
    else:
        written = _write_output(render_text(report, request.config, exit_code))
    if not written:
        return 2
    return exit_code


def _write_output(contents: str) -> bool:
    try:
        sys.stdout.write(contents)
        sys.stdout.flush()
    except OSError as error:
        try:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        except OSError:
            pass
        try:
            print(f"rtcheck: output_error: {error}", file=sys.stderr)
        except OSError:
            pass
        return False
    return True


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


def execute_request(request: CLIRequest) -> ScanExecution:
    if request.config.concretize:
        return ScanExecution(
            report=ScanReport(
                files=(),
                run_errors=(
                    RunError(
                        code="unsupported_option",
                        message="bounded file concretization is not available yet",
                    ),
                ),
            ),
            worker_pid=None,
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
    return run_scan_plan(
        plan,
        timeout_seconds=request.config.timeout_seconds,
        scan_timeout_seconds=request.config.scan_timeout_seconds,
    )
