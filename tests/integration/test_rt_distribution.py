from __future__ import annotations

import hashlib
import json
from importlib import metadata, resources
import subprocess
import sys
import textwrap
from pathlib import Path

from rtcheck.build_info import read_runtime_manifest


def test_installed_rt_matches_the_packaged_identity() -> None:
    manifest = read_runtime_manifest()
    jar = resources.files("rt").joinpath("automaton.jar")

    assert metadata.version("rt") == manifest["rt"]["version"]
    assert jar.is_file()
    assert hashlib.sha256(jar.read_bytes()).hexdigest() == manifest["resources"][
        "rt_automaton_jar_sha256"
    ]


def test_bundle_runtime_check_reports_a_missing_java_runtime(tmp_path: Path) -> None:
    repository = Path(__file__).parents[2]
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    environment = {
        "PATH": str(empty_path),
        "PYTHONNOUSERSITE": "1",
    }

    completed = subprocess.run(
        [sys.executable, str(repository / "packaging" / "check-runtime.py")],
        capture_output=True,
        check=False,
        cwd=tmp_path,
        env=environment,
        text=True,
    )

    assert completed.returncode == 2
    assert "Java 17 or newer was not found" in completed.stderr


def test_pinned_automaton_supports_a_basic_regular_type_operation() -> None:
    source = textwrap.dedent(
        """
        import json
        import jpype
        from jpype import JClass
        from rtcheck.build_info import read_runtime_manifest
        from rtcheck.rt_isolation import install_default_guards

        install_default_guards(lambda path, script: None)
        from rt.regular_types.stream_type import StreamType

        actual = StreamType.from_pattern("a")
        expected = StreamType.from_pattern("[ab]")
        assert actual.is_subtype(expected, with_witness=False)
        assert jpype.isJVMStarted()
        heap_limit = read_runtime_manifest()["runtime"]["java_heap_max_mb"]
        actual_heap = JClass("java.lang.Runtime").getRuntime().maxMemory()
        assert actual_heap <= heap_limit * 1024 * 1024
        arguments = JClass("java.lang.management.ManagementFactory").getRuntimeMXBean().getInputArguments()
        print(json.dumps({"max_heap": actual_heap, "jvm_arguments": [str(arg) for arg in arguments]}))
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", source],
        capture_output=True,
        check=False,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["max_heap"] <= 512 * 1024 * 1024
    assert "-XX:+ExitOnOutOfMemoryError" in result["jvm_arguments"]
