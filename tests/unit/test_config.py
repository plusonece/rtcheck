from __future__ import annotations

from pathlib import Path

import pytest

from rtcheck.config import ConfigError, ConfigOverrides, load_effective_config


def test_defaults_apply_without_a_project_config(tmp_path: Path) -> None:
    resolved = load_effective_config(tmp_path)

    assert resolved.workspace == tmp_path.resolve()
    assert resolved.source is None
    assert resolved.effective.fail_on == "error"
    assert resolved.effective.fail_on_incomplete is False
    assert resolved.effective.timeout_seconds == 30
    assert resolved.effective.scan_timeout_seconds == 120
    assert resolved.effective.exclude == ()
    assert resolved.effective.rules == ()


def test_nearest_git_worktree_file_selects_workspace_root(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    nested = repository / "scripts" / "nested"
    nested.mkdir(parents=True)
    (repository / ".git").write_text("gitdir: /tmp/worktree-data\n", encoding="utf-8")
    (repository / "rtcheck.toml").write_text(
        'fail_on = "warning"\nexclude = ["vendor/**"]\n',
        encoding="utf-8",
    )

    resolved = load_effective_config(nested)

    assert resolved.workspace == repository.resolve()
    assert resolved.source == (repository / "rtcheck.toml").resolve()
    assert resolved.effective.fail_on == "warning"
    assert resolved.effective.exclude == ("vendor/**",)


def test_cli_overrides_project_values_after_config_validation(tmp_path: Path) -> None:
    (tmp_path / "rtcheck.toml").write_text(
        'fail_on = "error"\n'
        "fail_on_incomplete = true\n"
        "timeout_seconds = 12\n"
        'exclude = ["vendor/**"]\n'
        "[rules]\nRTC003 = \"warning\"\n",
        encoding="utf-8",
    )

    resolved = load_effective_config(
        tmp_path,
        ConfigOverrides(fail_on="none", fail_on_incomplete=False, timeout_seconds=7),
    )

    assert resolved.effective.fail_on == "none"
    assert resolved.effective.fail_on_incomplete is False
    assert resolved.effective.timeout_seconds == 7
    assert resolved.effective.scan_timeout_seconds == 120
    assert resolved.effective.rules_dict() == {"RTC003": "warning"}


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        ('unknown_key = true\n', "unknown project configuration key"),
        ('fail_on = "notice"\n', "fail_on must be"),
        ("timeout_seconds = 0\n", "timeout_seconds must be"),
        ('concretize = true\n', "unknown project configuration key"),
        ('[rules]\nRTC999 = "error"\n', "unknown rule identifier"),
        ('[rules]\nRTC001 = "fatal"\n', "rules.RTC001 must be"),
        ('exclude = "vendor/**"\n', "exclude must be"),
        ("fail_on_incomplete = 1\n", "fail_on_incomplete must be"),
    ],
)
def test_invalid_config_is_rejected(
    tmp_path: Path,
    contents: str,
    message: str,
) -> None:
    (tmp_path / "rtcheck.toml").write_text(contents, encoding="utf-8")

    with pytest.raises(ConfigError, match=message):
        load_effective_config(tmp_path)
