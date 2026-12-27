"""Construct a controlled environment for an RT worker process."""

from __future__ import annotations

import os
from pathlib import Path


def create_engine_environment(
    scratch_root: Path,
    java_home: Path,
) -> dict[str, str]:
    """Keep Java, locale, temporary files, and RT user data predictable."""
    root = scratch_root.resolve()
    java_root = java_home.resolve()
    java_executable = java_root / "bin" / "java"
    if not java_executable.is_file() or not os.access(java_executable, os.X_OK):
        raise ValueError(f"Java executable not found under {java_root}")

    paths = {
        "home": root / "home",
        "config": root / "config",
        "cache": root / "cache",
        "data": root / "data",
        "tmp": root / "tmp",
    }
    for path in paths.values():
        path.mkdir(mode=0o700, parents=True, exist_ok=True)

    return {
        "HOME": str(paths["home"]),
        "JAVA_HOME": str(java_root),
        "PATH": os.pathsep.join((str(java_root / "bin"), os.defpath)),
        "XDG_CONFIG_HOME": str(paths["config"]),
        "XDG_CACHE_HOME": str(paths["cache"]),
        "XDG_DATA_HOME": str(paths["data"]),
        "TMPDIR": str(paths["tmp"]),
        "TMP": str(paths["tmp"]),
        "TEMP": str(paths["tmp"]),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "PYTHONNOUSERSITE": "1",
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
