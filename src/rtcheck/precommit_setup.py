"""Transactional initialization of the repository-local pre-commit hook."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any


HOOK_ID = "rtcheck"
HOOK_CONFIGURATION: dict[str, object] = {
    "id": HOOK_ID,
    "name": "RTCheck",
    "entry": "rtcheck --shell-only --",
    "language": "system",
    "stages": ["pre-commit"],
    "types": ["file"],
    "pass_filenames": True,
    "require_serial": True,
}


class PrecommitSetupError(RuntimeError):
    """Raised when pre-commit cannot be installed without losing user state."""


@dataclass(frozen=True)
class PrecommitSetupResult:
    repository_root: Path
    config_path: Path
    hook_path: Path
    config_changed: bool


@dataclass(frozen=True)
class _FileSnapshot:
    existed: bool
    kind: str | None = None
    contents: bytes | None = None
    mode: int | None = None
    link_target: str | None = None
    missing_parents: tuple[Path, ...] = ()


def initialize_precommit(invocation_directory: Path) -> PrecommitSetupResult:
    """Merge the RTCheck hook and install it through the pre-commit CLI."""
    repository_root = _repository_root(invocation_directory)
    executable = shutil.which("pre-commit")
    if executable is None:
        raise PrecommitSetupError(
            "pre-commit is not installed or is not on PATH; install it before "
            "running `rtcheck init --pre-commit`"
        )
    if shutil.which("rtcheck") is None:
        raise PrecommitSetupError(
            "rtcheck is not on PATH; install or activate RTCheck in the Git "
            "process environment before installing the hook"
        )

    _run_precommit(executable, ["--version"], repository_root)
    config_path = repository_root / ".pre-commit-config.yaml"
    original_contents, original_mode = _read_config(config_path)
    candidate_contents = _merge_configuration(original_contents)
    config_changed = candidate_contents != original_contents
    hook_path = _git_path(repository_root, "hooks/pre-commit")
    hook_snapshots = {
        path: _snapshot_file(path)
        for path in (hook_path, hook_path.with_name(f"{hook_path.name}.legacy"))
    }

    _validate_configuration(executable, repository_root, candidate_contents)

    if config_changed:
        try:
            _write_atomically(
                config_path,
                candidate_contents,
                original_mode if original_mode is not None else 0o644,
            )
        except OSError as error:
            raise PrecommitSetupError(
                f"cannot atomically update {config_path}: {error}"
            ) from error

    try:
        _run_precommit(
            executable,
            [
                "install",
                "--config",
                str(config_path),
                "--hook-type",
                "pre-commit",
            ],
            repository_root,
        )
        if not hook_path.is_file() or not os.access(hook_path, os.X_OK):
            raise PrecommitSetupError(
                f"pre-commit returned success but did not install an executable "
                f"hook at {hook_path}"
            )
        if config_path.read_bytes() != candidate_contents:
            raise PrecommitSetupError(
                ".pre-commit-config.yaml changed while the hook was being installed"
            )
    except Exception as error:
        rollback_errors = _rollback(
            config_path,
            original_contents,
            original_mode,
            candidate_contents,
            config_changed,
            hook_snapshots,
        )
        detail = f"pre-commit installation failed: {error}"
        if rollback_errors:
            detail += "; rollback problems: " + "; ".join(rollback_errors)
        raise PrecommitSetupError(detail) from error

    return PrecommitSetupResult(
        repository_root=repository_root,
        config_path=config_path,
        hook_path=hook_path,
        config_changed=config_changed,
    )


def _repository_root(invocation_directory: Path) -> Path:
    git = shutil.which("git")
    if git is None:
        raise PrecommitSetupError("Git is required to initialize pre-commit")
    try:
        completed = subprocess.run(
            [git, "rev-parse", "--show-toplevel"],
            cwd=invocation_directory.resolve(),
            capture_output=True,
            check=False,
        )
    except OSError as error:
        raise PrecommitSetupError(f"cannot run Git: {error}") from error
    if completed.returncode != 0:
        message = completed.stderr.decode("utf-8", errors="replace").strip()
        raise PrecommitSetupError(
            message or "current directory is not inside a Git repository"
        )
    root_text = completed.stdout.decode("utf-8", errors="surrogateescape").strip()
    if not root_text:
        raise PrecommitSetupError("Git returned an empty repository root")
    return Path(root_text).resolve()


def _git_path(repository_root: Path, path: str) -> Path:
    git = shutil.which("git")
    if git is None:
        raise PrecommitSetupError("Git is required to locate the hooks directory")
    try:
        completed = subprocess.run(
            [git, "rev-parse", "--git-path", path],
            cwd=repository_root,
            capture_output=True,
            check=False,
        )
    except OSError as error:
        raise PrecommitSetupError(f"cannot locate the Git hook path: {error}") from error
    if completed.returncode != 0:
        message = completed.stderr.decode("utf-8", errors="replace").strip()
        raise PrecommitSetupError(message or "Git could not locate the pre-commit hook")
    path_text = completed.stdout.decode("utf-8", errors="surrogateescape").strip()
    if not path_text:
        raise PrecommitSetupError("Git returned an empty hook path")
    resolved = Path(path_text)
    return resolved if resolved.is_absolute() else repository_root / resolved


def _run_precommit(
    executable: str,
    arguments: list[str],
    repository_root: Path,
) -> None:
    try:
        completed = subprocess.run(
            [executable, *arguments],
            cwd=repository_root,
            capture_output=True,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as error:
        raise PrecommitSetupError(f"cannot run pre-commit: {error}") from error
    if completed.returncode != 0:
        output = (completed.stderr + completed.stdout).strip()
        raise PrecommitSetupError(
            output or f"pre-commit {' '.join(arguments)} exited {completed.returncode}"
        )


def _read_config(path: Path) -> tuple[bytes | None, int | None]:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None, None
    except OSError as error:
        raise PrecommitSetupError(f"cannot inspect {path}: {error}") from error
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise PrecommitSetupError(
            f"{path} must be a regular, non-symlink file before RTCheck can update it"
        )
    try:
        return path.read_bytes(), stat.S_IMODE(metadata.st_mode)
    except OSError as error:
        raise PrecommitSetupError(f"cannot read {path}: {error}") from error


def _merge_configuration(contents: bytes | None) -> bytes:
    import yaml

    if contents is None:
        configuration: Any = {}
    else:
        try:
            configuration = yaml.safe_load(contents.decode("utf-8-sig"))
        except (UnicodeDecodeError, yaml.YAMLError) as error:
            raise PrecommitSetupError(
                f"cannot parse .pre-commit-config.yaml: {error}"
            ) from error
        if configuration is None:
            configuration = {}
    if not isinstance(configuration, dict):
        raise PrecommitSetupError(
            ".pre-commit-config.yaml must contain a top-level mapping"
        )

    repositories = configuration.get("repos", [])
    if not isinstance(repositories, list):
        raise PrecommitSetupError("the `repos` value must be a list")

    local_repositories: list[dict[str, object]] = []
    matching_hooks: list[tuple[object, bool]] = []
    for repository in repositories:
        if not isinstance(repository, dict):
            raise PrecommitSetupError("each `repos` entry must be a mapping")
        hooks = repository.get("hooks", [])
        if hooks is None:
            hooks = []
        if not isinstance(hooks, list):
            raise PrecommitSetupError("each hook collection must be a list")
        if repository.get("repo") == "local":
            local_repositories.append(repository)
        for hook in hooks:
            if isinstance(hook, dict) and hook.get("id") == HOOK_ID:
                matching_hooks.append((hook, repository.get("repo") == "local"))

    if matching_hooks:
        if (
            len(matching_hooks) != 1
            or not matching_hooks[0][1]
            or matching_hooks[0][0] != HOOK_CONFIGURATION
        ):
            raise PrecommitSetupError(
                "a hook named `rtcheck` already exists with a different "
                "configuration; resolve it before initializing RTCheck"
            )
        return contents if contents is not None else _dump_configuration(configuration)

    if local_repositories:
        hooks = local_repositories[0].setdefault("hooks", [])
        if not isinstance(hooks, list):
            raise PrecommitSetupError("the local hook collection must be a list")
        hooks.append(dict(HOOK_CONFIGURATION))
    else:
        repositories.append(
            {
                "repo": "local",
                "hooks": [dict(HOOK_CONFIGURATION)],
            }
        )
    configuration["repos"] = repositories
    return _dump_configuration(configuration)


def _dump_configuration(configuration: dict[str, object]) -> bytes:
    import yaml

    try:
        rendered = yaml.safe_dump(
            configuration,
            allow_unicode=True,
            default_flow_style=False,
            sort_keys=False,
            width=1000,
        )
    except yaml.YAMLError as error:
        raise PrecommitSetupError(f"cannot render pre-commit configuration: {error}") from error
    return rendered.encode("utf-8")


def _validate_configuration(
    executable: str,
    repository_root: Path,
    contents: bytes,
) -> None:
    path_text: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".rtcheck-pre-commit-",
            suffix=".yaml",
            dir=repository_root,
            delete=False,
        ) as temporary:
            temporary.write(contents)
            temporary.flush()
            os.fsync(temporary.fileno())
            path_text = temporary.name
        _run_precommit(executable, ["validate-config", path_text], repository_root)
    except OSError as error:
        raise PrecommitSetupError(
            f"cannot validate the candidate pre-commit configuration: {error}"
        ) from error
    finally:
        if path_text is not None:
            try:
                Path(path_text).unlink()
            except FileNotFoundError:
                pass


def _snapshot_file(path: Path) -> _FileSnapshot:
    missing_parents: list[Path] = []
    parent = path.parent
    while not parent.exists():
        missing_parents.append(parent)
        if parent == parent.parent:
            break
        parent = parent.parent
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return _FileSnapshot(
            existed=False,
            missing_parents=tuple(missing_parents),
        )
    except OSError as error:
        raise PrecommitSetupError(f"cannot inspect Git hook {path}: {error}") from error

    if stat.S_ISLNK(metadata.st_mode):
        try:
            link_target = os.readlink(path)
        except OSError as error:
            raise PrecommitSetupError(f"cannot inspect Git hook symlink {path}: {error}") from error
        return _FileSnapshot(
            existed=True,
            kind="symlink",
            link_target=link_target,
            missing_parents=tuple(missing_parents),
        )
    if not stat.S_ISREG(metadata.st_mode):
        raise PrecommitSetupError(f"Git hook path {path} is not a regular file or symlink")
    try:
        contents = path.read_bytes()
    except OSError as error:
        raise PrecommitSetupError(f"cannot read Git hook {path}: {error}") from error
    return _FileSnapshot(
        existed=True,
        kind="file",
        contents=contents,
        mode=stat.S_IMODE(metadata.st_mode),
        missing_parents=tuple(missing_parents),
    )


def _write_atomically(path: Path, contents: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_path = tempfile.mkstemp(
        prefix=f".{path.name}.",
        dir=path.parent,
    )
    try:
        with os.fdopen(descriptor, "wb") as temporary:
            temporary.write(contents)
            temporary.flush()
            os.fchmod(temporary.fileno(), mode)
            os.fsync(temporary.fileno())
        os.replace(temporary_path, path)
    finally:
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass


def _restore_file(path: Path, snapshot: _FileSnapshot) -> None:
    try:
        if path.exists() or path.is_symlink():
            if path.is_dir() and not path.is_symlink():
                raise PrecommitSetupError(f"refusing to remove directory at {path}")
            path.unlink()
        if snapshot.existed and snapshot.kind == "file":
            if snapshot.contents is None or snapshot.mode is None:
                raise PrecommitSetupError(f"file snapshot for {path} is incomplete")
            _write_atomically(path, snapshot.contents, snapshot.mode)
        elif snapshot.existed and snapshot.kind == "symlink":
            if snapshot.link_target is None:
                raise PrecommitSetupError(f"symlink snapshot for {path} is incomplete")
            path.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(snapshot.link_target, path)
        elif not snapshot.existed:
            for parent in snapshot.missing_parents:
                try:
                    parent.rmdir()
                except OSError:
                    break
    except OSError as error:
        raise PrecommitSetupError(f"cannot restore {path}: {error}") from error


def _rollback(
    config_path: Path,
    original_contents: bytes | None,
    original_mode: int | None,
    expected_contents: bytes,
    config_changed: bool,
    hook_snapshots: dict[Path, _FileSnapshot],
) -> list[str]:
    errors: list[str] = []
    if config_changed:
        try:
            current_contents = config_path.read_bytes()
            if current_contents == expected_contents:
                if original_contents is None:
                    config_path.unlink()
                else:
                    assert original_mode is not None
                    _write_atomically(config_path, original_contents, original_mode)
            else:
                errors.append(
                    f"{config_path} changed externally and was left untouched"
                )
        except OSError as error:
            errors.append(f"{config_path}: {error}")
    for path, snapshot in hook_snapshots.items():
        try:
            _restore_file(path, snapshot)
        except PrecommitSetupError as error:
            errors.append(str(error))
    return errors
