"""Write a hash inventory for all wheels in an RTCheck bundle."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from email.parser import Parser
from pathlib import Path
from zipfile import ZipFile


def package_name_key(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def wheel_metadata(path: Path) -> tuple[str, str]:
    with ZipFile(path) as archive:
        metadata_files = [
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        ]
        if len(metadata_files) != 1:
            raise ValueError(f"expected one wheel metadata file in {path.name}")
        metadata = Parser().parsestr(
            archive.read(metadata_files[0]).decode("utf-8")
        )
    name = metadata.get("Name")
    version = metadata.get("Version")
    if not name or not version:
        raise ValueError(f"wheel identity is missing in {path.name}")
    return name, version


def main(bundle_directory: Path, repository_root: Path) -> None:
    wheelhouse = bundle_directory / "wheelhouse"
    wheels = sorted(wheelhouse.glob("*.whl"))
    if not wheels:
        raise ValueError("bundle wheelhouse is empty")

    packages = []
    names = set()
    for wheel in wheels:
        name, version = wheel_metadata(wheel)
        normalized_name = package_name_key(name)
        if normalized_name in names:
            raise ValueError(f"duplicate wheel for {name}")
        names.add(normalized_name)
        packages.append(
            {
                "name": name,
                "version": version,
                "filename": wheel.name,
                "size_bytes": wheel.stat().st_size,
                "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
            }
        )

    if not {"rt", "rtcheck"}.issubset(names):
        raise ValueError("bundle must contain the RT and RTCheck wheels")

    runtime_manifest = json.loads(
        (bundle_directory / "runtime-manifest.json").read_text(encoding="utf-8")
    )
    package_versions = {
        package_name_key(package["name"]): package["version"]
        for package in packages
    }
    if package_versions.get("rt") != runtime_manifest["rt"]["version"]:
        raise ValueError("RT wheel version does not match the runtime manifest")
    if package_versions.get("shasta") != runtime_manifest["rt"]["shasta"]["version"]:
        raise ValueError("Shasta wheel version does not match the runtime manifest")
    if package_versions.get("rtcheck") != "0.1.0":
        raise ValueError("RTCheck wheel version does not match this bundle")
    if hashlib.sha256((repository_root / "uv.lock").read_bytes()).hexdigest() != (
        runtime_manifest["packaging"]["dependency_lock_sha256"]
    ):
        raise ValueError("uv.lock does not match the runtime manifest")
    patch = repository_root / "packaging/patches/rt-shasta-wheel-dependency.patch"
    if hashlib.sha256(patch.read_bytes()).hexdigest() != (
        runtime_manifest["packaging"]["rt_wheel_metadata_patch_sha256"]
    ):
        raise ValueError("RT wheel metadata patch does not match the runtime manifest")

    sys.path.insert(0, str(repository_root / "src"))
    from rtcheck.build_info import calculate_engine_build_id

    output = {
        "schema_version": 1,
        "target": "linux-x86_64-python3.12",
        "rt_revision": runtime_manifest["rt"]["revision"],
        "shasta_revision": runtime_manifest["rt"]["shasta"]["revision"],
        "model_profile": runtime_manifest["model_profile"]["id"],
        "engine_build_id": calculate_engine_build_id(runtime_manifest),
        "wheels": packages,
    }
    (bundle_directory / "wheelhouse-manifest.json").write_text(
        json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(
            "usage: write-bundle-manifest.py BUNDLE_DIRECTORY REPOSITORY_ROOT"
        )
    main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
