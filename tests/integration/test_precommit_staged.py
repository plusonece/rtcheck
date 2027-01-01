from __future__ import annotations

import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest


PRECOMMIT = Path(sys.executable).parent / "pre-commit"


@pytest.fixture(scope="module")
def c23_rtcheck(tmp_path_factory: pytest.TempPathFactory) -> Path:
    bundle_value = os.environ.get("RTCHECK_TEST_BUNDLE")
    if not bundle_value:
        pytest.skip("set RTCHECK_TEST_BUNDLE to a built Linux release candidate")

    root = tmp_path_factory.mktemp("precommit-staged-bundle")
    extract_root = root / "extracted"
    extract_root.mkdir()
    with tarfile.open(Path(bundle_value).resolve(strict=True), "r:gz") as archive:
        archive.extractall(extract_root, filter="data")
    bundle = next(extract_root.iterdir())
    environment_root = root / "candidate-venv"
    subprocess.run(
        [sys.executable, "-m", "venv", str(environment_root)],
        check=True,
    )
    install_environment = os.environ.copy()
    install_environment["PYTHON"] = str(environment_root / "bin" / "python")
    install_environment["PIP_NO_INDEX"] = "1"
    install_environment["PIP_CONFIG_FILE"] = os.devnull
    installed = subprocess.run(
        [str(bundle / "install.sh")],
        cwd=root,
        capture_output=True,
        check=False,
        env=install_environment,
        text=True,
    )
    assert installed.returncode == 0, installed.stdout + installed.stderr
    return environment_root / "bin" / "rtcheck"


def _environment(rtcheck: Path, *extra_paths: Path) -> dict[str, str]:
    environment = os.environ.copy()
    environment["PATH"] = os.pathsep.join(
        [
            *(str(path) for path in extra_paths),
            str(rtcheck.parent),
            str(PRECOMMIT.parent),
            environment.get("PATH", ""),
        ]
    )
    return environment


def _git(
    repository: Path,
    *arguments: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *arguments],
        cwd=repository,
        capture_output=True,
        check=False,
        env=env or os.environ.copy(),
        text=True,
    )


def _checked_git(repository: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    completed = _git(repository, *arguments)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return completed


def _repository(path: Path) -> Path:
    path.mkdir()
    _checked_git(path, "init", "--quiet")
    _checked_git(path, "config", "user.name", "RTCheck Tests")
    _checked_git(path, "config", "user.email", "rtcheck-tests@example.invalid")
    return path


def _initialize_hook(repository: Path, rtcheck: Path) -> dict[str, str]:
    environment = _environment(rtcheck)
    installed = subprocess.run(
        [str(rtcheck), "init", "--pre-commit"],
        cwd=repository,
        capture_output=True,
        check=False,
        env=environment,
        text=True,
    )
    assert installed.returncode == 0, installed.stdout + installed.stderr
    return environment


def _commit(
    repository: Path,
    message: str,
    environment: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return _git(repository, "commit", "-m", message, env=environment)


def _commit_precommit_configuration(
    repository: Path,
    environment: dict[str, str],
) -> None:
    _checked_git(repository, "add", ".pre-commit-config.yaml")
    setup_environment = environment.copy()
    setup_environment["SKIP"] = "rtcheck"
    result = _commit(repository, "enable pre-commit", setup_environment)
    assert result.returncode == 0, result.stdout + result.stderr


def test_precommit_uses_staged_content_and_restores_unstaged_changes(
    tmp_path: Path,
    c23_rtcheck: Path,
) -> None:
    repository = _repository(tmp_path / "staged-snapshot")
    script = repository / "deploy.sh"
    script.write_text("echo initial\n", encoding="utf-8")
    _checked_git(repository, "add", "deploy.sh")
    _checked_git(repository, "commit", "--quiet", "-m", "base")
    environment = _initialize_hook(repository, c23_rtcheck)
    _commit_precommit_configuration(repository, environment)

    staged_invalid = "echo invalid |\n"
    unstaged_valid = "echo input | echo output\n"
    script.write_text(staged_invalid, encoding="utf-8")
    _checked_git(repository, "add", "deploy.sh")
    script.write_text(unstaged_valid, encoding="utf-8")
    head_before = _checked_git(repository, "rev-parse", "HEAD").stdout.strip()

    blocked = _commit(repository, "reject staged invalid shell", environment)

    assert blocked.returncode != 0
    assert _checked_git(repository, "rev-parse", "HEAD").stdout.strip() == head_before
    assert script.read_text(encoding="utf-8") == unstaged_valid
    assert _checked_git(repository, "show", ":deploy.sh").stdout == staged_invalid

    staged_valid = "echo data | echo result\n"
    unstaged_invalid = "echo worktree invalid |\n"
    script.write_text(staged_valid, encoding="utf-8")
    _checked_git(repository, "add", "deploy.sh")
    script.write_text(unstaged_invalid, encoding="utf-8")

    committed = _commit(repository, "accept staged valid shell", environment)

    assert committed.returncode == 0, committed.stdout + committed.stderr
    assert _checked_git(repository, "show", "HEAD:deploy.sh").stdout == staged_valid
    assert script.read_text(encoding="utf-8") == unstaged_invalid
    assert _checked_git(repository, "diff", "--", "deploy.sh").stdout


def test_precommit_filters_text_exclusions_and_deleted_paths_but_finds_nonexec_shebang(
    tmp_path: Path,
    c23_rtcheck: Path,
) -> None:
    repository = _repository(tmp_path / "file-selection")
    (repository / "rtcheck.toml").write_text(
        'exclude = ["excluded.sh"]\n',
        encoding="utf-8",
    )
    (repository / "gone.sh").write_text("echo safe\n", encoding="utf-8")
    _checked_git(repository, "add", "rtcheck.toml", "gone.sh")
    _checked_git(repository, "commit", "--quiet", "-m", "base")
    environment = _initialize_hook(repository, c23_rtcheck)
    _commit_precommit_configuration(repository, environment)

    (repository / "notes.txt").write_text("echo malformed |\n", encoding="utf-8")
    (repository / "excluded.sh").write_text("echo malformed |\n", encoding="utf-8")
    _checked_git(repository, "add", "notes.txt", "excluded.sh")
    non_shell_or_excluded = _commit(repository, "ignore non-shell selections", environment)
    assert non_shell_or_excluded.returncode == 0, (
        non_shell_or_excluded.stdout + non_shell_or_excluded.stderr
    )

    no_exec_shell = repository / "tool"
    no_exec_shell.write_text("#!/bin/sh\necho malformed |\n", encoding="utf-8")
    no_exec_shell.chmod(0o644)
    _checked_git(repository, "add", "tool")
    blocked = _commit(repository, "detect shebang without executable bit", environment)
    assert blocked.returncode != 0
    assert no_exec_shell.stat().st_mode & 0o111 == 0

    _checked_git(repository, "reset", "--hard", "HEAD")
    _checked_git(repository, "rm", "gone.sh")
    deletion = _commit(repository, "delete a shell script", environment)
    assert deletion.returncode == 0, deletion.stdout + deletion.stderr


def test_precommit_batches_long_filename_lists_and_propagates_batch_failure(
    tmp_path: Path,
    c23_rtcheck: Path,
) -> None:
    repository = _repository(tmp_path / "batching")
    bulk_directory = repository / "bulk"
    bulk_directory.mkdir()
    paths: list[str] = []
    for index in range(600):
        name = f"f{index:04d}_" + "x" * 220 + ".sh"
        relative = Path("bulk") / name
        (repository / relative).write_text("echo standalone\n", encoding="utf-8")
        paths.append(relative.as_posix())
    _checked_git(repository, "add", "bulk")
    _checked_git(repository, "commit", "--quiet", "-m", "add batch sample files")
    environment = _initialize_hook(repository, c23_rtcheck)
    _commit_precommit_configuration(repository, environment)

    wrapper_directory = tmp_path / "wrapper-bin"
    wrapper_directory.mkdir()
    batch_log = tmp_path / "rtcheck-batches.log"
    wrapper = wrapper_directory / "rtcheck"
    wrapper.write_text(
        "#!" + sys.executable + "\n"
        "import os, sys\n"
        f"with open({str(batch_log)!r}, 'a', encoding='utf-8') as log:\n"
        "    log.write('batch\\n')\n"
        f"target = {str(c23_rtcheck)!r}\n"
        "os.execv(target, [target, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    environment = _environment(c23_rtcheck, wrapper_directory)

    for relative in paths:
        (repository / relative).write_text("echo first batch\n", encoding="utf-8")
    _checked_git(repository, "add", "bulk")
    passed = _commit(repository, "scan multiple argument batches", environment)

    assert passed.returncode == 0, passed.stdout + passed.stderr
    first_run_batches = len(batch_log.read_text(encoding="utf-8").splitlines())
    assert first_run_batches >= 2

    head_before = _checked_git(repository, "rev-parse", "HEAD").stdout.strip()
    for relative in paths[:-1]:
        (repository / relative).write_text("echo second batch\n", encoding="utf-8")
    (repository / paths[-1]).write_text("echo malformed |\n", encoding="utf-8")
    _checked_git(repository, "add", "bulk")
    batch_log.write_text("", encoding="utf-8")
    failed_batch = _commit(repository, "reject nonzero batch", environment)

    assert failed_batch.returncode != 0
    assert _checked_git(repository, "rev-parse", "HEAD").stdout.strip() == head_before
    assert len(batch_log.read_text(encoding="utf-8").splitlines()) >= 2
