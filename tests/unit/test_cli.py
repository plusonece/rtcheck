from __future__ import annotations

import subprocess
import sys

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
    assert main(["--version"]) == 0
    version = capsys.readouterr().out.strip()
    assert version.startswith("rtcheck 0.1.0 (RT 0.1.0 @ 76d4e58bf7ab")
    assert "model rt-stream-0.1.0-byte-0-255-no-lf-v1" in version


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
