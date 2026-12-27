"""Discover and order shell script inputs for all RTCheck entry points."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Iterable, Sequence
from pathlib import Path

from pathspec import GitIgnoreSpec

from rtcheck.config import ResolvedConfig
from rtcheck.result import RunError, ScanPlan


SHELL_SUFFIXES = {".bash", ".sh"}
SHELL_NAMES = {
    "ash",
    "bash",
    "csh",
    "dash",
    "fish",
    "ksh",
    "mksh",
    "sh",
    "tcsh",
    "yash",
    "zsh",
}
ENV_OPTIONS_WITH_ARGUMENTS = {"-C", "--chdir", "-u", "--unset"}


def create_scan_plan(
    inputs: Sequence[str | Path],
    invocation_directory: Path,
    config: ResolvedConfig,
    shell_only: bool = False,
) -> ScanPlan:
    """Resolve inputs, apply exclusions, and return a stable file order."""
    invocation = invocation_directory.resolve()
    workspace = config.workspace.resolve()
    exclude_spec = (
        GitIgnoreSpec.from_lines(config.effective.exclude)
        if config.effective.exclude
        else None
    )
    selected: dict[Path, str] = {}
    excluded: set[Path] = set()
    run_errors: list[RunError] = []

    for raw_input in inputs:
        provided_path = Path(raw_input)
        input_path = (
            provided_path
            if provided_path.is_absolute()
            else invocation / provided_path
        )
        try:
            if input_path.is_file():
                _consider_file(
                    input_path,
                    workspace,
                    exclude_spec,
                    shell_only,
                    selected,
                    excluded,
                    run_errors,
                )
            elif input_path.is_dir() and not input_path.is_symlink():
                _consider_directory(
                    input_path.resolve(),
                    workspace,
                    exclude_spec,
                    selected,
                    excluded,
                    run_errors,
                )
            else:
                run_errors.append(
                    RunError(
                        code="invalid_input",
                        message="path does not name a regular file or directory",
                        path=_display_path(input_path, workspace),
                    )
                )
        except OSError as error:
            run_errors.append(
                RunError(
                    code="discovery_error",
                    message=str(error),
                    path=_display_path(input_path, workspace),
                )
            )

    ordered = sorted(selected, key=lambda path: selected[path])
    return ScanPlan(
        workspace=workspace,
        paths=tuple(ordered),
        excluded_count=len(excluded),
        run_errors=tuple(run_errors),
    )


def _consider_directory(
    directory: Path,
    workspace: Path,
    exclude_spec: GitIgnoreSpec | None,
    selected: dict[Path, str],
    excluded: set[Path],
    run_errors: list[RunError],
) -> None:
    if directory == workspace / ".git" or ".git" in directory.parts:
        run_errors.append(
            RunError(
                code="invalid_input",
                message="Git metadata directories are not scanned",
                path=_display_path(directory, workspace),
            )
        )
        return

    try:
        directory.relative_to(workspace)
    except ValueError:
        candidates = _walk_directory(directory, run_errors, workspace)
    else:
        if (workspace / ".git").exists():
            candidates = _git_directory_files(directory, workspace, run_errors)
        else:
            candidates = _walk_directory(directory, run_errors, workspace)

    for candidate in candidates:
        if candidate.is_symlink() or not candidate.is_file():
            continue
        if _is_excluded(candidate, workspace, exclude_spec):
            excluded.add(candidate.resolve())
            continue
        if _is_shell_file(candidate, run_errors, workspace):
            resolved = candidate.resolve()
            selected[resolved] = _display_path(resolved, workspace)


def _git_directory_files(
    directory: Path,
    workspace: Path,
    run_errors: list[RunError],
) -> Iterable[Path]:
    git_path = shutil.which("git")
    if git_path is None:
        run_errors.append(
            RunError(
                code="discovery_error",
                message="Git is required to apply repository ignore rules",
                path=_display_path(directory, workspace),
            )
        )
        return ()

    relative_directory = directory.relative_to(workspace).as_posix() or "."
    command = [
        git_path,
        "ls-files",
        "--cached",
        "--others",
        "--exclude-per-directory=.gitignore",
        "-z",
        "--",
        relative_directory,
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=workspace,
            capture_output=True,
            check=False,
        )
    except OSError as error:
        run_errors.append(
            RunError(
                code="discovery_error",
                message=f"cannot enumerate Git files: {error}",
                path=_display_path(directory, workspace),
            )
        )
        return ()

    if completed.returncode != 0:
        message = completed.stderr.decode("utf-8", errors="replace").strip()
        run_errors.append(
            RunError(
                code="discovery_error",
                message=message or "Git file enumeration failed",
                path=_display_path(directory, workspace),
            )
        )
        return ()

    return tuple(
        workspace / os.fsdecode(item)
        for item in completed.stdout.split(b"\0")
        if item
    )


def _walk_directory(
    directory: Path,
    run_errors: list[RunError],
    workspace: Path,
) -> Iterable[Path]:
    discovered: list[Path] = []

    def record_error(error: OSError) -> None:
        run_errors.append(
            RunError(
                code="discovery_error",
                message=str(error),
                path=_display_path(Path(error.filename or directory), workspace),
            )
        )

    for root, child_directories, filenames in os.walk(
        directory,
        topdown=True,
        followlinks=False,
        onerror=record_error,
    ):
        root_path = Path(root)
        child_directories[:] = sorted(
            name
            for name in child_directories
            if name != ".git" and not (root_path / name).is_symlink()
        )
        discovered.extend(
            root_path / name
            for name in sorted(filenames)
            if name != ".git"
        )
    return tuple(discovered)


def _consider_file(
    path: Path,
    workspace: Path,
    exclude_spec: GitIgnoreSpec | None,
    shell_only: bool,
    selected: dict[Path, str],
    excluded: set[Path],
    run_errors: list[RunError],
) -> None:
    resolved = path.resolve(strict=True)
    if not resolved.is_file():
        run_errors.append(
            RunError(
                code="invalid_input",
                message="path does not resolve to a regular file",
                path=_display_path(resolved, workspace),
            )
        )
        return
    if _is_excluded(resolved, workspace, exclude_spec):
        excluded.add(resolved)
        return
    if shell_only and not _is_shell_file(resolved, run_errors, workspace):
        return
    selected[resolved] = _display_path(resolved, workspace)


def _is_excluded(
    path: Path,
    workspace: Path,
    exclude_spec: GitIgnoreSpec | None,
) -> bool:
    if exclude_spec is None:
        return False
    try:
        relative_path = path.relative_to(workspace).as_posix()
    except ValueError:
        return False
    return exclude_spec.match_file(relative_path)


def _is_shell_file(
    path: Path,
    run_errors: list[RunError],
    workspace: Path,
) -> bool:
    if path.suffix.lower() in SHELL_SUFFIXES:
        return True

    try:
        with path.open("rb") as script:
            first_line = script.readline(4096).decode("utf-8", errors="replace")
    except OSError as error:
        run_errors.append(
            RunError(
                code="discovery_error",
                message=f"cannot inspect shell shebang: {error}",
                path=_display_path(path, workspace),
            )
        )
        return False

    return _has_shell_shebang(first_line)


def _has_shell_shebang(first_line: str) -> bool:
    if not first_line.startswith("#!"):
        return False
    try:
        tokens = shlex.split(first_line[2:].strip(), posix=True)
    except ValueError:
        return False
    if not tokens:
        return False

    executable = Path(tokens[0]).name.lower()
    arguments = tokens[1:]
    if executable == "env":
        arguments = _env_command_arguments(arguments)
        if not arguments:
            return False
        executable = Path(arguments[0]).name.lower()
        arguments = arguments[1:]
    if executable == "busybox":
        return any(Path(argument).name.lower() in SHELL_NAMES for argument in arguments)
    return executable in SHELL_NAMES


def _env_command_arguments(arguments: list[str]) -> list[str]:
    result = list(arguments)
    while result:
        option = result[0]
        if option in {"-S", "--split-string"}:
            result.pop(0)
            continue
        if option in ENV_OPTIONS_WITH_ARGUMENTS:
            result = result[2:]
            continue
        if option.startswith("-") or "=" in option:
            result.pop(0)
            continue
        break
    return result


def _display_path(path: Path, workspace: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(workspace).as_posix()
    except ValueError:
        return resolved.as_posix()
