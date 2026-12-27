from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

import pytest

from rtcheck.runtime_env import create_engine_environment, locate_java_home


def test_engine_environment_uses_private_directories_and_an_explicit_jdk(
    tmp_path: Path,
) -> None:
    java_path = shutil.which("java")
    if java_path is None:
        pytest.skip("Java is required for the RT runtime")
    java_home = Path(java_path).resolve().parent.parent
    scratch_root = tmp_path / "worker"

    environment = create_engine_environment(scratch_root, java_home)

    assert environment["JAVA_HOME"] == str(java_home)
    assert environment["PATH"].split(os.pathsep)[0] == str(java_home / "bin")
    assert environment["XDG_DATA_HOME"] == str(scratch_root / "data")
    assert environment["LC_ALL"] == "C.UTF-8"
    assert environment["TZ"] == "UTC"
    assert "PYTHONPATH" not in environment
    assert "CLASSPATH" not in environment
    assert "JAVA_TOOL_OPTIONS" not in environment

    for name in ("home", "config", "cache", "data", "tmp"):
        mode = stat.S_IMODE((scratch_root / name).stat().st_mode)
        assert mode == 0o700


def test_engine_environment_rejects_a_missing_java_executable(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="Java executable not found"):
        create_engine_environment(tmp_path / "worker", tmp_path / "missing-jdk")


def test_locate_java_home_uses_java_home_or_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    java_path = shutil.which("java")
    if java_path is None:
        pytest.skip("Java is required for the RT runtime")
    expected = Path(java_path).resolve().parent.parent

    monkeypatch.setenv("JAVA_HOME", str(expected))
    assert locate_java_home() == expected

    monkeypatch.delenv("JAVA_HOME")
    monkeypatch.setenv("PATH", str(expected / "bin"))
    assert locate_java_home() == expected


def test_locate_java_home_rejects_an_invalid_explicit_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JAVA_HOME", str(tmp_path / "missing-jdk"))

    with pytest.raises(ValueError, match="JAVA_HOME does not contain"):
        locate_java_home()
