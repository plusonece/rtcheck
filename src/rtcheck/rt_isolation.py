"""Install the default isolation guards required by the pinned RT adapter."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path


def install_default_guards(
    on_blocked_concretization: Callable[[str, Path], None],
) -> None:
    """Disable user model overrides and unbounded parser file reads."""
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

    registry._load_user_yaml_resolvers = lambda: {}
    registry._load_aliases = lambda: {}

    def block_file_concretization(path: str, script: Path) -> str:
        on_blocked_concretization(path, script)
        return ".*"

    parser._concretize_file_to_pattern = block_file_concretization
