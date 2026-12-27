from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from rtcheck.config import load_effective_config
from rtcheck.discovery import create_scan_plan


def write_file(path: Path, content: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def initialize_repository(path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(path)], check=True)


def test_directory_discovery_uses_repo_ignore_rules_and_shared_shell_recognition(
    tmp_path: Path,
) -> None:
    repository = tmp_path / "repository"
    scripts = repository / "scripts"
    scripts.mkdir(parents=True)
    initialize_repository(repository)
    write_file(
        repository / ".gitignore",
        "ignored-untracked.sh\nnested/skip.sh\n",
    )
    write_file(repository / "rtcheck.toml", 'exclude = ["vendor/*", "!vendor/keep.sh"]\n')
    write_file(scripts / "tracked.sh", "echo tracked\n")
    write_file(scripts / "ignored-untracked.sh", "echo ignored\n")
    write_file(scripts / "build.BASH", "echo extension\n")
    extensionless = write_file(scripts / "deploy", "#!/usr/bin/env -S bash -eu\necho deploy\n")
    extensionless.chmod(0o644)
    write_file(scripts / "ordinary.txt", "ordinary text\n")
    write_file(scripts / "with-shebang.txt", "#!/bin/dash\necho from shebang\n")
    unusual_name = scripts / "with space\n雪.sh"
    write_file(unusual_name, "echo unicode path\n")
    write_file(repository / "nested" / "skip.sh", "echo skipped by nested ignore\n")
    write_file(repository / "nested" / "keep.bash", "echo nested\n")
    write_file(repository / "vendor" / "drop.sh", "echo excluded by project config\n")
    write_file(repository / "vendor" / "keep.sh", "echo re-included by project config\n")
    write_file(scripts / "global-ignore.sh", "echo global exclude must not apply\n")
    global_ignore = tmp_path / "global-gitignore"
    write_file(global_ignore, "global-ignore.sh\n")
    subprocess.run(
        ["git", "-C", str(repository), "config", "core.excludesFile", str(global_ignore)],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repository), "add", ".gitignore", "rtcheck.toml", "scripts/tracked.sh"],
        check=True,
    )

    plan = create_scan_plan(["scripts", "nested", "vendor", "scripts"], repository, load_effective_config(repository))

    assert [path.relative_to(repository).as_posix() for path in plan.paths] == [
        "nested/keep.bash",
        "scripts/build.BASH",
        "scripts/deploy",
        "scripts/global-ignore.sh",
        "scripts/tracked.sh",
        "scripts/with space\n雪.sh",
        "scripts/with-shebang.txt",
        "vendor/keep.sh",
    ]
    assert plan.excluded_count == 1
    assert plan.run_errors == ()

    explicit_ignored = create_scan_plan(
        ["scripts/ignored-untracked.sh"],
        repository,
        load_effective_config(repository),
    )
    assert explicit_ignored.paths == ((scripts / "ignored-untracked.sh").resolve(),)


def test_explicit_files_accept_non_shell_inputs_and_resolve_file_symlinks(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    text_file = write_file(workspace / "ordinary.txt", "plain text\n")
    shell_target = write_file(workspace / "deploy", "#!/bin/sh\necho ok\n")
    shell_link = workspace / "deploy-link"
    shell_link.symlink_to(shell_target)
    write_file(workspace / ".gitignore", "ordinary.txt\n")

    plan = create_scan_plan(
        ["ordinary.txt", "deploy-link", "ordinary.txt"],
        workspace,
        load_effective_config(workspace),
    )

    assert plan.paths == (shell_target.resolve(), text_file.resolve())
    assert plan.excluded_count == 0


def test_explicit_project_excludes_apply_inside_the_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    excluded = write_file(workspace / "vendor" / "blocked.sh", "echo blocked\n")
    outside = write_file(tmp_path / "outside.sh", "echo outside\n")
    write_file(workspace / "rtcheck.toml", 'exclude = ["vendor/**"]\n')

    plan = create_scan_plan(
        ["vendor/blocked.sh", str(outside)],
        workspace,
        load_effective_config(workspace),
    )

    assert plan.paths == (outside.resolve(),)
    assert plan.excluded_count == 1


def test_directory_walk_skips_symlinks_and_git_metadata(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    initialize_repository(workspace)
    write_file(workspace / "scripts" / "real.sh", "echo real\n")
    write_file(workspace / ".git" / "hooks" / "fake.sh", "echo metadata\n")
    linked_directory = workspace / "linked"
    linked_directory.symlink_to(workspace / "scripts", target_is_directory=True)
    subprocess.run(
        ["git", "-C", str(workspace), "add", "scripts/real.sh"],
        check=True,
    )

    plan = create_scan_plan(
        ["."],
        workspace,
        load_effective_config(workspace),
    )

    assert [path.relative_to(workspace).as_posix() for path in plan.paths] == [
        "scripts/real.sh"
    ]


def test_non_git_directory_scan_walks_files_and_skips_symlink_directories(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    write_file(workspace / "scripts" / "real.sh", "echo real\n")
    (workspace / "linked").symlink_to(workspace / "scripts", target_is_directory=True)

    plan = create_scan_plan(["."], workspace, load_effective_config(workspace))

    assert [path.relative_to(workspace).as_posix() for path in plan.paths] == [
        "scripts/real.sh"
    ]


def test_worktree_file_paths_use_the_worktree_root(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    initialize_repository(repository)
    subprocess.run(
        ["git", "-C", str(repository), "config", "user.name", "RTCheck test"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repository), "config", "user.email", "rtcheck-test@example.invalid"],
        check=True,
    )
    write_file(repository / "README", "test repository\n")
    subprocess.run(["git", "-C", str(repository), "add", "README"], check=True)
    subprocess.run(
        ["git", "-C", str(repository), "commit", "-qm", "initial"],
        check=True,
    )
    worktree = tmp_path / "worktree with space"
    subprocess.run(
        ["git", "-C", str(repository), "worktree", "add", "-q", "-b", "test-worktree", str(worktree)],
        check=True,
    )
    script = write_file(worktree / "scripts" / "new.sh", "echo worktree\n")

    resolved = load_effective_config(worktree / "scripts")
    plan = create_scan_plan(["."], worktree / "scripts", resolved)

    assert resolved.workspace == worktree.resolve()
    assert plan.paths == (script.resolve(),)
    assert plan.run_errors == ()


def test_invalid_input_is_reported_without_discarding_other_paths(
    tmp_path: Path,
) -> None:
    script = write_file(tmp_path / "good.sh", "echo good\n")

    plan = create_scan_plan(
        ["missing.sh", "good.sh"],
        tmp_path,
        load_effective_config(tmp_path),
    )

    assert plan.paths == (script.resolve(),)
    assert len(plan.run_errors) == 1
    assert plan.run_errors[0].code == "invalid_input"
    assert plan.run_errors[0].path == "missing.sh"


@pytest.mark.parametrize(
    ("shebang", "expected"),
    [
        ("#!/bin/sh", True),
        ("#!/usr/bin/env bash", True),
        ("#!/usr/bin/env -S zsh -e", True),
        ("#!/usr/bin/busybox sh", True),
        ("#!/usr/bin/env python3", False),
        ("echo not a shebang", False),
    ],
)
def test_shebang_recognizer(shebang: str, expected: bool) -> None:
    from rtcheck.discovery import _has_shell_shebang

    assert _has_shell_shebang(shebang) is expected
