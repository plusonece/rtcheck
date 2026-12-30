"""Install the default isolation guards required by the pinned RT adapter."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Iterator


_ORIGINAL_CONCRETIZE_FILE_TO_PATTERN: Callable[[str, Path], str] | None = None
_CONCRETIZE_HOOK_LOCK = RLock()


def _install_jvm_heap_limit() -> None:
    import jpype

    current_start_jvm = jpype.startJVM
    if getattr(current_start_jvm, "_rtcheck_heap_limited", False):
        return
    if jpype.isJVMStarted():
        raise RuntimeError("JVM started before RTCheck installed its heap limit")

    from rtcheck.build_info import read_runtime_manifest

    runtime = read_runtime_manifest()["runtime"]
    heap_limit_mb = runtime["java_heap_max_mb"]
    exit_on_oom = runtime["java_exit_on_out_of_memory"]
    original_start_jvm = current_start_jvm

    def start_jvm_with_heap_limit(*args, **kwargs):
        arguments = [
            argument
            for argument in args
            if not (isinstance(argument, str) and argument.startswith("-Xmx"))
        ]
        arguments.insert(0, f"-Xmx{heap_limit_mb}m")
        if exit_on_oom and "-XX:+ExitOnOutOfMemoryError" not in arguments:
            arguments.insert(0, "-XX:+ExitOnOutOfMemoryError")
        return original_start_jvm(*arguments, **kwargs)

    setattr(start_jvm_with_heap_limit, "_rtcheck_heap_limited", True)
    jpype.startJVM = start_jvm_with_heap_limit


def install_default_guards(
    on_blocked_concretization: Callable[[str, Path], None],
) -> None:
    """Disable user model overrides and unbounded parser file reads."""
    global _ORIGINAL_CONCRETIZE_FILE_TO_PATTERN
    _install_jvm_heap_limit()
    from rt.regular_types.database import registry
    from rt.shell import parser

    if getattr(registry, "_loaded", None) is not False:
        raise RuntimeError("RT model registry must not be loaded before isolation")
    if not all(
        callable(getattr(module, attribute, None))
        for module, attribute in (
            (registry, "_load_user_yaml_resolvers"),
            (registry, "_load_aliases"),
            (parser, "_concretize_file_to_pattern"),
        )
    ):
        raise RuntimeError("the pinned RT isolation hooks are unavailable")

    if _ORIGINAL_CONCRETIZE_FILE_TO_PATTERN is None:
        _ORIGINAL_CONCRETIZE_FILE_TO_PATTERN = parser._concretize_file_to_pattern

    registry._load_user_yaml_resolvers = lambda: {}
    registry._load_aliases = lambda: {}

    def block_file_concretization(path: str, script: Path) -> str:
        on_blocked_concretization(path, script)
        return ".*"

    parser._concretize_file_to_pattern = block_file_concretization


@contextmanager
def allow_bounded_concretization(
    handler: Callable[[str, Path], str],
) -> Iterator[None]:
    """Temporarily route parser concretization through an RTCheck bound."""
    from rt.shell import parser

    with _CONCRETIZE_HOOK_LOCK:
        previous = parser._concretize_file_to_pattern
        parser._concretize_file_to_pattern = handler
        try:
            yield
        finally:
            parser._concretize_file_to_pattern = previous


def concretize_bounded_snapshot(path: Path, script: Path) -> str:
    """Apply the pinned RT encoder to a file snapshot already bounded by RTCheck."""
    if _ORIGINAL_CONCRETIZE_FILE_TO_PATTERN is None:
        raise RuntimeError("RT concretization hook is unavailable")
    return _ORIGINAL_CONCRETIZE_FILE_TO_PATTERN(str(path), script)
