"""Command-line entry point for RTCheck."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from rtcheck import __version__
from rtcheck.build_info import format_runtime_version
from rtcheck.config import ConfigOverrides, EffectiveConfig, load_effective_config


@dataclass(frozen=True)
class CLIRequest:
    paths: tuple[str, ...]
    output_format: str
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
        create_request(args, Path.cwd())
    except ValueError as error:
        print(f"rtcheck: config_error: {error}", file=sys.stderr)
        return 2

    print(
        "rtcheck: script scanning is not available in this development build",
        file=sys.stderr,
    )
    return 2


def positive_integer(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def create_request(args: argparse.Namespace, invocation_directory: Path) -> CLIRequest:
    overrides = ConfigOverrides(
        fail_on=args.fail_on,
        fail_on_incomplete=args.fail_on_incomplete,
        timeout_seconds=args.timeout_seconds,
        scan_timeout_seconds=args.scan_timeout_seconds,
        require_checked_pipeline=args.require_checked_pipeline,
        concretize=args.concretize,
    )
    resolved = load_effective_config(invocation_directory, overrides)
    return CLIRequest(
        paths=tuple(args.paths),
        output_format=args.format,
        workspace=resolved.workspace,
        config_source=resolved.source,
        config=resolved.effective,
    )
