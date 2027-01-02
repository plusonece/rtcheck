from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest


REPOSITORY = Path(__file__).parents[2]
FIXTURE_PATHS = (
    "tests/corpus/scripts/literal-redundant-filter.sh",
    "tests/corpus/scripts/text-variable-filter.sh",
)


def test_cli_precommit_hook_and_action_have_identical_results(
    tmp_path: Path,
) -> None:
    action_report_value = os.environ.get("RTCHECK_ACTION_REPORT")
    if not action_report_value:
        pytest.skip("set RTCHECK_ACTION_REPORT to the preceding Action JSON report")
    action_report = _read_report(Path(action_report_value))
    empty_action_report = _required_action_report("RTCHECK_EMPTY_ACTION_REPORT")
    excluded_action_report = _required_action_report("RTCHECK_EXCLUDED_ACTION_REPORT")

    rtcheck = Path(sys.executable).parent / "rtcheck"
    pre_commit = shutil.which("pre-commit")
    assert rtcheck.is_file(), f"RTCheck is not installed beside {sys.executable}"
    assert pre_commit is not None, "pre-commit is required for the parity check"

    repository = tmp_path / "hook-repository"
    repository.mkdir()
    _git(repository, "init", "--quiet")
    _git(repository, "config", "user.name", "RTCheck parity test")
    _git(repository, "config", "user.email", "rtcheck-parity@example.invalid")
    for relative_path in FIXTURE_PATHS:
        destination = repository / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((REPOSITORY / relative_path).read_bytes())

    hook_report_path = tmp_path / "precommit-report.json"
    hook_arguments_path = tmp_path / "precommit-arguments.json"
    wrapper_directory = tmp_path / "bin"
    wrapper_directory.mkdir()
    wrapper = wrapper_directory / "rtcheck"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, subprocess, sys\n"
        "from pathlib import Path\n"
        "arguments = sys.argv[1:]\n"
        "Path(os.environ['RTCHECK_HOOK_ARGUMENTS']).write_text("
        "json.dumps(arguments), encoding='utf-8')\n"
        "result = subprocess.run([os.environ['RTCHECK_REAL'], '--format', 'json', "
        "*arguments], capture_output=True, text=True, check=False)\n"
        "Path(os.environ['RTCHECK_HOOK_REPORT']).write_text("
        "result.stdout, encoding='utf-8')\n"
        "sys.stdout.write(result.stdout)\n"
        "sys.stderr.write(result.stderr)\n"
        "raise SystemExit(result.returncode)\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    environment = os.environ.copy()
    environment["PATH"] = os.pathsep.join(
        (
            str(wrapper_directory),
            str(rtcheck.parent),
            str(Path(pre_commit).parent),
            environment.get("PATH", ""),
        )
    )
    environment["RTCHECK_REAL"] = str(rtcheck)
    environment["RTCHECK_HOOK_REPORT"] = str(hook_report_path)
    environment["RTCHECK_HOOK_ARGUMENTS"] = str(hook_arguments_path)

    _git(repository, "add", *FIXTURE_PATHS)
    _git(repository, "commit", "--quiet", "-m", "seed parity fixtures", env=environment)
    initialized = subprocess.run(
        [str(rtcheck), "init", "--pre-commit"],
        cwd=repository,
        env=environment,
        capture_output=True,
        check=False,
        text=True,
    )
    assert initialized.returncode == 0, initialized.stdout + initialized.stderr

    _git(repository, "add", ".pre-commit-config.yaml")
    setup_environment = environment.copy()
    setup_environment["SKIP"] = "rtcheck"
    _git(
        repository,
        "commit",
        "--quiet",
        "-m",
        "enable pre-commit",
        env=setup_environment,
    )

    hook_report = _run_hook_commit(
        repository,
        environment,
        FIXTURE_PATHS,
        hook_arguments_path,
        hook_report_path,
        "run RTCheck pre-commit hook",
    )
    cli_report = _run_cli(rtcheck, repository, environment, FIXTURE_PATHS)
    assert _semantic_result(action_report) == _semantic_result(cli_report)
    assert _semantic_result(hook_report) == _semantic_result(cli_report)

    non_shell_path = "tests/corpus/notes.txt"
    non_shell_file = repository / non_shell_path
    non_shell_file.write_text("documentation only\n", encoding="utf-8")
    hook_empty_report = _run_hook_commit(
        repository,
        environment,
        (non_shell_path,),
        hook_arguments_path,
        hook_report_path,
        "check non-shell staged file",
    )
    cli_empty_report = _run_cli(rtcheck, repository, environment, (non_shell_path,))
    assert empty_action_report["summary"]["selected"] == 0
    assert _semantic_result(empty_action_report) == _semantic_result(cli_empty_report)
    assert _semantic_result(hook_empty_report) == _semantic_result(cli_empty_report)

    config_path = repository / "rtcheck.toml"
    config_path.write_text(
        'exclude = ["tests/corpus/scripts/literal-redundant-filter.sh"]\n',
        encoding="utf-8",
    )
    _git(repository, "add", "rtcheck.toml")
    config_environment = environment.copy()
    config_environment["SKIP"] = "rtcheck"
    _git(
        repository,
        "commit",
        "--quiet",
        "-m",
        "configure one excluded shell fixture",
        env=config_environment,
    )
    for relative_path in FIXTURE_PATHS:
        path = repository / relative_path
        path.write_text(
            path.read_text(encoding="utf-8").rstrip() + "\n# excluded fixture update\n",
            encoding="utf-8",
        )
    hook_excluded_report = _run_hook_commit(
        repository,
        environment,
        FIXTURE_PATHS,
        hook_arguments_path,
        hook_report_path,
        "check configured exclusion",
    )
    cli_excluded_report = _run_cli(rtcheck, repository, environment, FIXTURE_PATHS)
    assert excluded_action_report["summary"]["selected"] == 1
    assert excluded_action_report["summary"]["excluded"] == 1
    assert _semantic_result(excluded_action_report) == _semantic_result(
        cli_excluded_report
    )
    assert _semantic_result(hook_excluded_report) == _semantic_result(
        cli_excluded_report
    )


def _run_hook_commit(
    repository: Path,
    environment: dict[str, str],
    paths: tuple[str, ...],
    hook_arguments_path: Path,
    hook_report_path: Path,
    message: str,
) -> dict[str, Any]:
    for relative_path in paths:
        path = repository / relative_path
        if path.suffix == ".sh":
            path.write_text(
                path.read_text(encoding="utf-8").rstrip()
                + "\n# parity fixture update\n",
                encoding="utf-8",
            )
    _git(repository, "add", *paths)
    committed = _git(repository, "commit", "-m", message, env=environment)
    assert committed.returncode == 0, committed.stdout + committed.stderr
    assert "RTCheck" in committed.stdout + committed.stderr
    arguments = json.loads(hook_arguments_path.read_text(encoding="utf-8"))
    assert arguments[:2] == ["--shell-only", "--"]
    assert set(arguments[2:]) == set(paths)
    assert len(arguments[2:]) == len(paths)
    return _read_report(hook_report_path)


def _run_cli(
    rtcheck: Path,
    repository: Path,
    environment: dict[str, str],
    paths: tuple[str, ...],
) -> dict[str, Any]:
    completed = subprocess.run(
        [str(rtcheck), "--format", "json", "--shell-only", "--", *paths],
        cwd=repository,
        env=environment,
        capture_output=True,
        check=False,
        text=True,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return json.loads(completed.stdout)


def _required_action_report(name: str) -> dict[str, Any]:
    value = os.environ.get(name)
    if not value:
        pytest.skip(f"set {name} to the preceding Action JSON report")
    return _read_report(Path(value))


def _git(
    repository: Path,
    *arguments: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=repository,
        env=env or os.environ.copy(),
        capture_output=True,
        check=False,
        text=True,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return completed


def _read_report(path: Path) -> dict[str, Any]:
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["schema_version"] == 1
    return report


def _semantic_result(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": report["schema_version"],
        "tool": report.get("tool"),
        "config_source": report.get("config_source"),
        "effective_config": report.get("effective_config"),
        "files": report.get("files", []),
        "run_errors": report.get("run_errors", []),
        "summary": report.get("summary"),
        "exit_code": report["exit_code"],
    }
