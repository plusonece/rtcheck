from __future__ import annotations

import pytest

from rtcheck.cli import main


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
    with pytest.raises(SystemExit) as raised:
        main(["--version"])

    assert raised.value.code == 0
    assert capsys.readouterr().out.strip() == "rtcheck 0.1.0"


def test_scan_requires_a_path(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2

    error = capsys.readouterr().err
    assert "provide a shell script or directory" in error
