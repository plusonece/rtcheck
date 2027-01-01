from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest


def test_linux_bundle_installs_offline_and_runs_the_pinned_engine(
    tmp_path: Path,
) -> None:
    bundle_path_value = os.environ.get("RTCHECK_TEST_BUNDLE")
    if not bundle_path_value:
        pytest.skip("set RTCHECK_TEST_BUNDLE to a built Linux bundle")

    bundle_path = Path(bundle_path_value).resolve(strict=True)
    extract_root = tmp_path / "bundle"
    extract_root.mkdir()
    with tarfile.open(bundle_path, "r:gz") as archive:
        archive.extractall(extract_root, filter="data")
    bundle_directory = next(extract_root.iterdir())

    required_bundle_files = (
        "README.md",
        "runtime-manifest.json",
        "runtime-requirements.txt",
        "wheelhouse-manifest.json",
        "THIRD_PARTY_NOTICES.md",
        "SHA256SUMS",
        "patches/rt-shasta-wheel-dependency.patch",
    )
    assert all((bundle_directory / item).is_file() for item in required_bundle_files)
    assert "Install from the candidate" in (bundle_directory / "README.md").read_text(
        encoding="utf-8"
    )
    assert any((bundle_directory / "licenses").iterdir())
    assert any((bundle_directory / "wheelhouse").glob("rtcheck-*.whl"))

    virtual_environment = tmp_path / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", str(virtual_environment)],
        check=True,
    )
    python_executable = virtual_environment / "bin" / "python"
    install_environment = os.environ.copy()
    install_environment["PYTHON"] = str(python_executable)
    install_environment["PIP_NO_INDEX"] = "1"
    install_environment["PIP_CONFIG_FILE"] = os.devnull

    installed = subprocess.run(
        [str(bundle_directory / "install.sh")],
        capture_output=True,
        check=False,
        env=install_environment,
        text=True,
    )
    assert installed.returncode == 0, installed.stdout + installed.stderr

    version = subprocess.run(
        [str(virtual_environment / "bin" / "rtcheck"), "--version"],
        capture_output=True,
        check=False,
        cwd=tmp_path,
        text=True,
    )
    assert version.returncode == 0, version.stderr
    assert "RT 0.1.0 @ 76d4e58bf7ab" in version.stdout
    assert "build " in version.stdout

    java_path = shutil.which("java")
    assert java_path is not None
    java_home = Path(java_path).resolve().parent.parent
    analysis_script = """
import hashlib
import json
import os
import subprocess
import sys
from importlib import resources
from pathlib import Path

from rtcheck.runtime_env import create_engine_environment

scratch = Path(sys.argv[1])
java_home = Path(sys.argv[2])
engine_environment = create_engine_environment(scratch / "engine", java_home)
os.environ.clear()
os.environ.update(engine_environment)

from rtcheck.result import FileStatus
from rtcheck.rt_adapter import RTAdapter
from rtcheck.build_info import read_runtime_manifest

workspace = scratch / "workspace"
workspace.mkdir()
script = workspace / "deploy.sh"
script.write_text(
    '# @assert_output "echo abc" : "def"\\necho abc | echo done\\n',
    encoding="utf-8",
)
adapter = RTAdapter(temporary_directory=Path(engine_environment["TMPDIR"]))
result = adapter.analyze_file(script, workspace)
manifest = read_runtime_manifest()
jar = resources.files("rt").joinpath("automaton.jar")
jar_sha256 = hashlib.sha256(jar.read_bytes()).hexdigest()
assert result.status == FileStatus.CHECKED
assert result.diagnostics[0].witness == "abc"
assert jar_sha256 == manifest["resources"]["rt_automaton_jar_sha256"]

cli = Path(sys.executable).with_name("rtcheck")
cli_scan = subprocess.run(
    [str(cli), "--format", "json", "--require-checked-pipeline", script.name],
    cwd=workspace,
    capture_output=True,
    check=False,
    env=engine_environment,
    text=True,
)
assert cli_scan.returncode == 0, cli_scan.stdout + cli_scan.stderr
cli_report = json.loads(cli_scan.stdout)
assert cli_report["schema_version"] == 1
assert cli_report["files"][0]["status"] == "checked"
assert cli_report["files"][0]["diagnostics"][0]["witness"] == "abc"

marker = workspace / "must-not-be-created"
non_executed_script = workspace / "static-only.sh"
non_executed_script.write_text(
    f"touch {marker} | echo done\\n", encoding="utf-8"
)
adapter.analyze_file(non_executed_script, workspace)
assert not marker.exists()
print(json.dumps({"status": result.status.value, "witness": result.diagnostics[0].witness}))
"""
    analysis = subprocess.run(
        [
            str(python_executable),
            "-c",
            analysis_script,
            str(tmp_path),
            str(java_home),
        ],
        capture_output=True,
        check=False,
        env=install_environment,
        cwd=tmp_path,
        text=True,
    )
    assert analysis.returncode == 0, analysis.stdout + analysis.stderr
    assert json.loads(analysis.stdout) == {"status": "checked", "witness": "abc"}

    manifest = json.loads(
        (bundle_directory / "wheelhouse-manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["target"] == "linux-x86_64-python3.12"
    assert manifest["engine_build_id"]
    assert f"build {manifest['engine_build_id'][:12]}" in version.stdout
    assert any(wheel["name"] == "rt" for wheel in manifest["wheels"])
    assert any(wheel["name"] == "shasta" for wheel in manifest["wheels"])
    assert any(
        wheel["name"] == "pathspec" and wheel["version"] == "1.1.1"
        for wheel in manifest["wheels"]
    )
    for wheel in manifest["wheels"]:
        wheel_path = bundle_directory / "wheelhouse" / wheel["filename"]
        assert wheel_path.stat().st_size == wheel["size_bytes"]
        assert hashlib.sha256(wheel_path.read_bytes()).hexdigest() == wheel["sha256"]

    checksum_path = bundle_path.with_suffix(bundle_path.suffix + ".sha256")
    expected_checksum = checksum_path.read_text(encoding="utf-8").split()[0]
    assert hashlib.sha256(bundle_path.read_bytes()).hexdigest() == expected_checksum
