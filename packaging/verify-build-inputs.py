"""Verify locked inputs before building the Linux runtime bundle."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(repository_root: Path, rt_archive: Path, shasta_archive: Path) -> None:
    manifest = json.loads(
        (repository_root / "src/rtcheck/runtime-manifest.json").read_text(
            encoding="utf-8"
        )
    )
    packaging = manifest["packaging"]
    inputs = {
        "dependency_lock_sha256": repository_root / "uv.lock",
        "rt_wheel_metadata_patch_sha256": (
            repository_root / "packaging/patches/rt-shasta-wheel-dependency.patch"
        ),
        "rt_source_archive_sha256": rt_archive,
        "shasta_source_archive_sha256": shasta_archive,
    }

    for field, path in inputs.items():
        if digest(path) != packaging[field]:
            raise SystemExit(f"runtime input does not match the manifest: {path}")

    print("RT, Shasta, dependency lock, and packaging patch match the manifest.")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit(
            "usage: verify-build-inputs.py REPOSITORY_ROOT RT_ARCHIVE SHASTA_ARCHIVE"
        )
    main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve())
