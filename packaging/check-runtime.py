"""Check the platform and runtime required by the Linux V1 bundle."""

from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path


def find_java() -> Path | None:
    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        return Path(java_home) / "bin" / "java"
    java_path = shutil.which("java")
    return Path(java_path) if java_path else None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--require-venv", action="store_true")
    args = parser.parse_args()

    if platform.system() != "Linux" or platform.machine() != "x86_64":
        print("RTCheck V1 bundle supports Linux x86-64", file=sys.stderr)
        return 2
    if sys.version_info[:2] != (3, 12):
        print("RTCheck V1 bundle requires Python 3.12", file=sys.stderr)
        return 2
    if args.require_venv and sys.prefix == sys.base_prefix:
        print("activate a Python 3.12 virtual environment first", file=sys.stderr)
        return 2

    java_executable = find_java()
    if java_executable is None or not java_executable.is_file():
        print("Java 17 or newer was not found", file=sys.stderr)
        return 2

    completed = subprocess.run(
        [str(java_executable), "-version"],
        capture_output=True,
        check=False,
        text=True,
    )
    version_output = completed.stderr + completed.stdout
    match = re.search(r'version "(?P<major>\d+)', version_output)
    if completed.returncode != 0 or match is None or int(match.group("major")) < 17:
        print("Java 17 or newer is required", file=sys.stderr)
        return 2

    print(f"Python {platform.python_version()} on Linux x86-64")
    print(f"Java {match.group('major')} detected at {java_executable}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
