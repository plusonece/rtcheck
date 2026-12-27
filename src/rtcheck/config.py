"""Project configuration loading and CLI override resolution."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


DEFAULT_FAIL_ON = "error"
DEFAULT_FAIL_ON_INCOMPLETE = False
DEFAULT_TIMEOUT_SECONDS = 30
DEFAULT_SCAN_TIMEOUT_SECONDS = 120
VALID_FAIL_ON = {"none", "error", "warning"}
VALID_RULE_LEVELS = {"error", "warning", "off"}
KNOWN_RULES = {"RTC001", "RTC002", "RTC003"}
KNOWN_PROJECT_KEYS = {
    "exclude",
    "fail_on",
    "fail_on_incomplete",
    "timeout_seconds",
    "scan_timeout_seconds",
    "rules",
}


class ConfigError(ValueError):
    """Raised when rtcheck.toml cannot produce a valid effective config."""


@dataclass(frozen=True)
class ConfigOverrides:
    fail_on: str | None = None
    fail_on_incomplete: bool | None = None
    timeout_seconds: int | None = None
    scan_timeout_seconds: int | None = None
    require_checked_pipeline: bool = False
    concretize: bool = False


@dataclass(frozen=True)
class EffectiveConfig:
    exclude: tuple[str, ...] = ()
    fail_on: str = DEFAULT_FAIL_ON
    fail_on_incomplete: bool = DEFAULT_FAIL_ON_INCOMPLETE
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    scan_timeout_seconds: int = DEFAULT_SCAN_TIMEOUT_SECONDS
    require_checked_pipeline: bool = False
    concretize: bool = False
    rules: tuple[tuple[str, str], ...] = ()

    def rules_dict(self) -> dict[str, str]:
        return dict(self.rules)


@dataclass(frozen=True)
class ResolvedConfig:
    workspace: Path
    source: Path | None
    effective: EffectiveConfig


def resolve_workspace(invocation_directory: Path) -> Path:
    """Use the nearest containing Git repository or the invocation directory."""
    invocation = invocation_directory.resolve()
    for directory in (invocation, *invocation.parents):
        if (directory / ".git").exists():
            return directory
    return invocation


def load_effective_config(
    invocation_directory: Path,
    overrides: ConfigOverrides | None = None,
) -> ResolvedConfig:
    """Load and validate project settings before applying CLI overrides."""
    options = overrides or ConfigOverrides()
    workspace = resolve_workspace(invocation_directory)
    config_path = workspace / "rtcheck.toml"
    project_values = _read_project_config(config_path)

    exclude = project_values.get("exclude", ())
    fail_on = project_values.get("fail_on", DEFAULT_FAIL_ON)
    fail_on_incomplete = project_values.get(
        "fail_on_incomplete", DEFAULT_FAIL_ON_INCOMPLETE
    )
    timeout_seconds = project_values.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    scan_timeout_seconds = project_values.get(
        "scan_timeout_seconds", DEFAULT_SCAN_TIMEOUT_SECONDS
    )
    rules = project_values.get("rules", {})

    effective = EffectiveConfig(
        exclude=tuple(exclude),
        fail_on=options.fail_on if options.fail_on is not None else fail_on,
        fail_on_incomplete=(
            options.fail_on_incomplete
            if options.fail_on_incomplete is not None
            else fail_on_incomplete
        ),
        timeout_seconds=(
            options.timeout_seconds
            if options.timeout_seconds is not None
            else timeout_seconds
        ),
        scan_timeout_seconds=(
            options.scan_timeout_seconds
            if options.scan_timeout_seconds is not None
            else scan_timeout_seconds
        ),
        require_checked_pipeline=options.require_checked_pipeline,
        concretize=options.concretize,
        rules=tuple(sorted(rules.items())),
    )
    return ResolvedConfig(
        workspace=workspace,
        source=config_path if config_path.is_file() else None,
        effective=effective,
    )


def _read_project_config(path: Path) -> dict[str, Any]:
    if not path.exists() and not path.is_symlink():
        return {}
    if not path.is_file():
        raise ConfigError("rtcheck.toml must be a regular file")

    try:
        with path.open("rb") as config_file:
            data = tomllib.load(config_file)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"cannot read rtcheck.toml: {error}") from error

    unknown_keys = set(data) - KNOWN_PROJECT_KEYS
    if unknown_keys:
        names = ", ".join(sorted(unknown_keys))
        raise ConfigError(f"unknown project configuration key(s): {names}")

    exclude = data.get("exclude", [])
    if not isinstance(exclude, list) or any(
        not isinstance(pattern, str) or "\x00" in pattern for pattern in exclude
    ):
        raise ConfigError("exclude must be an array of path patterns")

    fail_on = data.get("fail_on", DEFAULT_FAIL_ON)
    if not isinstance(fail_on, str) or fail_on not in VALID_FAIL_ON:
        raise ConfigError("fail_on must be 'none', 'error', or 'warning'")

    fail_on_incomplete = data.get(
        "fail_on_incomplete", DEFAULT_FAIL_ON_INCOMPLETE
    )
    if type(fail_on_incomplete) is not bool:
        raise ConfigError("fail_on_incomplete must be a boolean")

    timeout_seconds = _positive_config_integer(
        data.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS), "timeout_seconds"
    )
    scan_timeout_seconds = _positive_config_integer(
        data.get("scan_timeout_seconds", DEFAULT_SCAN_TIMEOUT_SECONDS),
        "scan_timeout_seconds",
    )
    rules = _read_rule_config(data.get("rules", {}))

    return {
        "exclude": exclude,
        "fail_on": fail_on,
        "fail_on_incomplete": fail_on_incomplete,
        "timeout_seconds": timeout_seconds,
        "scan_timeout_seconds": scan_timeout_seconds,
        "rules": rules,
    }


def _positive_config_integer(value: Any, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ConfigError(f"{name} must be a positive integer")
    return value


def _read_rule_config(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ConfigError("rules must be a table")

    rules: dict[str, str] = {}
    for rule_id, level in value.items():
        if rule_id not in KNOWN_RULES:
            raise ConfigError(f"unknown rule identifier: {rule_id}")
        if not isinstance(level, str) or level not in VALID_RULE_LEVELS:
            raise ConfigError(
                f"rules.{rule_id} must be 'error', 'warning', or 'off'"
            )
        rules[rule_id] = level
    return rules
