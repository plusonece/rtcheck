from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import rtcheck.precommit_setup as precommit_setup
from rtcheck.precommit_setup import PrecommitSetupError, initialize_precommit


RTCHECK = Path(sys.executable).parent / "rtcheck"
PRECOMMIT = Path(sys.executable).parent / "pre-commit"


def git(repository: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=repository,
        capture_output=True,
        check=False,
        text=True,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return completed


def initialize_repository(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "--quiet")
    git(path, "config", "user.name", "RTCheck Tests")
    git(path, "config", "user.email", "rtcheck-tests@example.invalid")
    return path


def run_rtcheck(repository: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(RTCHECK), *arguments],
        cwd=repository,
        capture_output=True,
        check=False,
        env=os.environ.copy(),
        text=True,
    )


def hook_configuration(repository: Path) -> tuple[Path, dict[str, object]]:
    config_path = repository / ".pre-commit-config.yaml"
    configuration = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    hooks = [
        hook
        for repo in configuration["repos"]
        for hook in repo.get("hooks", [])
        if hook.get("id") == "rtcheck"
    ]
    assert len(hooks) == 1
    return config_path, hooks[0]


def test_init_precommit_creates_and_idempotently_reuses_the_hook(
    tmp_path: Path,
) -> None:
    repository = initialize_repository(tmp_path / "new-repository")

    first = run_rtcheck(repository, "init", "--pre-commit")

    assert first.returncode == 0, first.stdout + first.stderr
    config_path, hook = hook_configuration(repository)
    assert hook == {
        "id": "rtcheck",
        "name": "RTCheck",
        "entry": "rtcheck --shell-only --",
        "language": "system",
        "stages": ["pre-commit"],
        "types": ["file"],
        "pass_filenames": True,
        "require_serial": True,
    }
    precommit_hook = Path(git(repository, "rev-parse", "--git-path", "hooks/pre-commit").stdout.strip())
    if not precommit_hook.is_absolute():
        precommit_hook = repository / precommit_hook
    assert precommit_hook.is_file()
    assert os.access(precommit_hook, os.X_OK)
    config_contents = config_path.read_bytes()

    second = run_rtcheck(repository, "init", "--pre-commit")

    assert second.returncode == 0, second.stdout + second.stderr
    assert config_path.read_bytes() == config_contents
    assert len(yaml.safe_load(config_contents)["repos"]) == 1


def test_init_precommit_merges_existing_local_hooks_and_preserves_mode(
    tmp_path: Path,
) -> None:
    repository = initialize_repository(tmp_path / "existing-repository")
    config_path = repository / ".pre-commit-config.yaml"
    config_path.write_text(
        "default_install_hook_types: [pre-commit]\n"
        "repos:\n"
        "  - repo: local\n"
        "    hooks:\n"
        "      - id: existing-check\n"
        "        name: Existing check\n"
        "        entry: python -c 'print(1)'\n"
        "        language: system\n"
        "        types: [file]\n",
        encoding="utf-8",
    )
    config_path.chmod(0o600)
    original = yaml.safe_load(config_path.read_text(encoding="utf-8"))

    result = initialize_precommit(repository)

    assert result.config_changed is True
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    merged = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert merged["default_install_hook_types"] == ["pre-commit"]
    assert [hook["id"] for hook in merged["repos"][0]["hooks"]] == [
        "existing-check",
        "rtcheck",
    ]
    assert merged["repos"][0]["hooks"][0] == original["repos"][0]["hooks"][0]
    validated = subprocess.run(
        [str(PRECOMMIT), "validate-config", str(config_path)],
        cwd=repository,
        capture_output=True,
        check=False,
        text=True,
    )
    assert validated.returncode == 0, validated.stdout + validated.stderr


def test_init_precommit_rejects_conflicting_hook_without_changing_user_files(
    tmp_path: Path,
) -> None:
    repository = initialize_repository(tmp_path / "conflict-repository")
    config_path = repository / ".pre-commit-config.yaml"
    config_path.write_text(
        "repos:\n"
        "  - repo: local\n"
        "    hooks:\n"
        "      - id: rtcheck\n"
        "        name: Different RTCheck\n"
        "        entry: other-command\n"
        "        language: system\n"
        "        types: [file]\n",
        encoding="utf-8",
    )
    config_before = config_path.read_bytes()
    hook_path = Path(git(repository, "rev-parse", "--git-path", "hooks/pre-commit").stdout.strip())
    if not hook_path.is_absolute():
        hook_path = repository / hook_path
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    old_hook = b"#!/bin/sh\nexit 0\n"
    hook_path.write_bytes(old_hook)
    hook_path.chmod(0o751)

    result = run_rtcheck(repository, "init", "--pre-commit")

    assert result.returncode == 2
    assert "different configuration" in result.stderr
    assert config_path.read_bytes() == config_before
    assert hook_path.read_bytes() == old_hook
    assert stat.S_IMODE(hook_path.stat().st_mode) == 0o751


def test_init_precommit_keeps_a_preexisting_hook_in_migration_mode(
    tmp_path: Path,
) -> None:
    repository = initialize_repository(tmp_path / "legacy-hook-repository")
    hook_path = Path(git(repository, "rev-parse", "--git-path", "hooks/pre-commit").stdout.strip())
    if not hook_path.is_absolute():
        hook_path = repository / hook_path
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    old_hook = b"#!/bin/sh\necho prior-hook\n"
    hook_path.write_bytes(old_hook)
    hook_path.chmod(0o751)

    result = initialize_precommit(repository)

    legacy_path = hook_path.with_name(f"{hook_path.name}.legacy")
    assert result.hook_path == hook_path
    assert hook_path.is_file() and os.access(hook_path, os.X_OK)
    assert legacy_path.read_bytes() == old_hook
    assert stat.S_IMODE(legacy_path.stat().st_mode) == 0o751


def test_install_failure_restores_config_hook_contents_and_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = initialize_repository(tmp_path / "rollback-repository")
    config_path = repository / ".pre-commit-config.yaml"
    config_path.write_text(
        "repos:\n"
        "  - repo: local\n"
        "    hooks:\n"
        "      - id: existing-check\n"
        "        name: Existing\n"
        "        entry: true\n"
        "        language: system\n",
        encoding="utf-8",
    )
    config_path.chmod(0o640)
    config_before = config_path.read_bytes()
    hook_path = Path(git(repository, "rev-parse", "--git-path", "hooks/pre-commit").stdout.strip())
    if not hook_path.is_absolute():
        hook_path = repository / hook_path
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    old_hook = b"#!/bin/sh\necho prior-hook\n"
    hook_path.write_bytes(old_hook)
    hook_path.chmod(0o751)
    precommit_module = __import__("rtcheck.precommit_setup", fromlist=["unused"])
    real_which = shutil.which

    def find_command(name: str) -> str | None:
        if name == "pre-commit":
            return "/test/pre-commit"
        if name == "rtcheck":
            return str(RTCHECK)
        return real_which(name)

    def fake_precommit(
        executable: str,
        arguments: list[str],
        repository_root: Path,
    ) -> None:
        if arguments and arguments[0] == "install":
            legacy_path = hook_path.with_name(f"{hook_path.name}.legacy")
            os.replace(hook_path, legacy_path)
            hook_path.write_bytes(b"#!/bin/sh\necho new-hook\n")
            hook_path.chmod(0o755)
            raise PrecommitSetupError("simulated install failure")

    monkeypatch.setattr(precommit_module.shutil, "which", find_command)
    monkeypatch.setattr(precommit_module, "_run_precommit", fake_precommit)

    with pytest.raises(PrecommitSetupError, match="simulated install failure"):
        initialize_precommit(repository)

    assert config_path.read_bytes() == config_before
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o640
    assert hook_path.read_bytes() == old_hook
    assert stat.S_IMODE(hook_path.stat().st_mode) == 0o751
    assert not hook_path.with_name(f"{hook_path.name}.legacy").exists()


def test_init_precommit_uses_git_resolved_worktree_root_and_hook_path(
    tmp_path: Path,
) -> None:
    repository = initialize_repository(tmp_path / "main-repository")
    (repository / "seed.txt").write_text("seed\n", encoding="utf-8")
    git(repository, "add", "seed.txt")
    git(repository, "commit", "--quiet", "-m", "seed")
    worktree = tmp_path / "linked-worktree"
    git(repository, "worktree", "add", "--quiet", "-b", "topic", str(worktree))

    result = initialize_precommit(worktree)

    expected_hook_path = Path(
        git(worktree, "rev-parse", "--git-path", "hooks/pre-commit").stdout.strip()
    )
    if not expected_hook_path.is_absolute():
        expected_hook_path = worktree / expected_hook_path
    assert result.repository_root == worktree.resolve()
    assert result.config_path == worktree / ".pre-commit-config.yaml"
    assert result.hook_path == expected_hook_path
    assert result.config_path.is_file()
    assert os.access(result.hook_path, os.X_OK)


def test_init_precommit_reports_missing_framework_without_writing_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = initialize_repository(tmp_path / "no-pre-commit")
    real_which = shutil.which

    def find_command(name: str) -> str | None:
        if name == "pre-commit":
            return None
        return real_which(name)

    monkeypatch.setattr(precommit_setup.shutil, "which", find_command)

    with pytest.raises(PrecommitSetupError, match="pre-commit is not installed"):
        initialize_precommit(repository)

    assert not (repository / ".pre-commit-config.yaml").exists()
