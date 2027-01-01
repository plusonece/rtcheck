from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from rtcheck.cli import create_request, main, parse_arguments
from rtcheck.coordinator import ScanExecution
from rtcheck.result import RunError, ScanReport


def test_help_is_available_without_the_analysis_engine(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as raised:
        main(["--help"])

    assert raised.value.code == 0
    assert "Check data contracts across shell pipelines." in capsys.readouterr().out


def test_version_is_available_without_the_analysis_engine(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--version"]) == 0
    version = capsys.readouterr().out.strip()
    assert version.startswith("rtcheck 0.1.0 (RT 0.1.0 @ 76d4e58bf7ab")
    assert "model rt-stream-0.1.0-byte-0-255-no-lf-v2" in version


def test_version_does_not_import_the_analysis_engine() -> None:
    source = (
        "import sys; from rtcheck.cli import main; "
        "assert main(['--version']) == 0; "
        "assert 'rt' not in sys.modules and 'jpype' not in sys.modules"
    )
    completed = subprocess.run(
        [sys.executable, "-c", source],
        capture_output=True,
        check=False,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert "RT 0.1.0 @ 76d4e58bf7ab" in completed.stdout


def test_scan_requires_a_path(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2

    error = capsys.readouterr().err
    assert "provide a shell script or directory" in error


def test_cli_options_resolve_to_one_effective_request(tmp_path: Path) -> None:
    (tmp_path / "rtcheck.toml").write_text(
        'fail_on = "warning"\nscan_timeout_seconds = 90\n',
        encoding="utf-8",
    )
    arguments = parse_arguments(
        [
            "--format",
            "json",
            "--fail-on",
            "none",
            "--timeout",
            "7",
            "--require-checked-pipeline",
            "--concretize",
            "--",
            "-draft.sh",
        ]
    )

    request = create_request(arguments, tmp_path)

    assert request.paths == ("-draft.sh",)
    assert request.output_format == "json"
    assert request.workspace == tmp_path.resolve()
    assert request.config_source == (tmp_path / "rtcheck.toml").resolve()
    assert request.config.fail_on == "none"
    assert request.config.timeout_seconds == 7
    assert request.config.scan_timeout_seconds == 90
    assert request.config.require_checked_pipeline is True
    assert request.config.concretize is True


def test_shell_only_is_resolved_for_precommit_file_lists(tmp_path: Path) -> None:
    arguments = parse_arguments(["--shell-only", "--", "script with spaces.sh"])

    request = create_request(arguments, tmp_path)

    assert request.shell_only is True
    assert request.paths == ("script with spaces.sh",)


def test_init_help_documents_precommit_setup(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["init", "--help"]) == 0

    output = capsys.readouterr().out
    assert "--pre-commit" in output


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ([], None),
        (["--fail-on-incomplete"], True),
        (["--no-fail-on-incomplete"], False),
    ],
    ids=["project-value", "enable", "disable"],
)
def test_incomplete_coverage_switch_has_explicit_positive_and_negative_forms(
    arguments: list[str],
    expected: bool | None,
) -> None:
    parsed = parse_arguments([*arguments, "script.sh"])

    assert parsed.fail_on_incomplete is expected


def test_incomplete_coverage_switches_are_mutually_exclusive() -> None:
    with pytest.raises(SystemExit) as raised:
        parse_arguments(
            ["--fail-on-incomplete", "--no-fail-on-incomplete", "script.sh"]
        )

    assert raised.value.code == 2


def test_cli_rejects_nonpositive_timeout() -> None:
    with pytest.raises(SystemExit) as raised:
        parse_arguments(["--timeout", "0", "script.sh"])

    assert raised.value.code == 2


def test_cli_reports_config_error_before_attempting_a_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "rtcheck.toml").write_text("fail_on = 0\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert main(["script.sh"]) == 2

    assert "config_error" in capsys.readouterr().err


@pytest.mark.parametrize("signal_exit", [130, 143])
def test_cli_preserves_signal_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    signal_exit: int,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "rtcheck.cli.execute_request",
        lambda request: ScanExecution(
            report=ScanReport(
                files=(),
                run_errors=(RunError("interrupted", "scan interrupted"),),
            ),
            worker_pid=1,
            exit_code_override=signal_exit,
        ),
    )

    assert main(["--format", "json", "script.sh"]) == signal_exit
    assert json.loads(capsys.readouterr().out)["exit_code"] == signal_exit
