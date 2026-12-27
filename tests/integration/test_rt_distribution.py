from __future__ import annotations

import hashlib
from importlib import metadata, resources
import subprocess
import sys
import textwrap

from rtcheck.build_info import read_runtime_manifest


def test_installed_rt_matches_the_packaged_identity() -> None:
    manifest = read_runtime_manifest()
    jar = resources.files("rt").joinpath("automaton.jar")

    assert metadata.version("rt") == manifest["rt"]["version"]
    assert jar.is_file()
    assert hashlib.sha256(jar.read_bytes()).hexdigest() == manifest["resources"][
        "rt_automaton_jar_sha256"
    ]


def test_pinned_automaton_supports_a_basic_regular_type_operation() -> None:
    source = textwrap.dedent(
        """
        import jpype
        from rt.regular_types.stream_type import StreamType

        actual = StreamType.from_pattern("a")
        expected = StreamType.from_pattern("[ab]")
        assert actual.is_subtype(expected, with_witness=False)
        assert jpype.isJVMStarted()
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", source],
        capture_output=True,
        check=False,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
