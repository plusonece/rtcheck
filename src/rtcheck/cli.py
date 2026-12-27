"""Command-line entry point for RTCheck."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from rtcheck import __version__
from rtcheck.build_info import format_runtime_version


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
        "paths",
        nargs="*",
        metavar="PATH",
        help="shell scripts or directories to scan",
    )
    return parser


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

    print(
        "rtcheck: script scanning is not available in this development build",
        file=sys.stderr,
    )
    return 2
