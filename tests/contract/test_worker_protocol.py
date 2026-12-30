from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from rtcheck.coordinator import WorkerClient, WorkerProtocolError


def java_home() -> Path:
    executable = shutil.which("java")
    assert executable is not None
    return Path(executable).resolve().parent.parent


def test_worker_handshake_and_sequential_requests(tmp_path: Path) -> None:
    first = tmp_path / "first.sh"
    first.write_text("echo abc | grep -F abc\n", encoding="utf-8")
    second = tmp_path / "second.sh"
    second.write_text("echo one | echo two\n", encoding="utf-8")
    workspace = tmp_path.resolve()

    with WorkerClient(java_home(), scratch_parent=tmp_path) as worker:
        pid = worker.pid
        ready = worker.ready
        first_result = worker.scan(first, workspace)
        second_result = worker.scan(second, workspace)

        assert worker.pid == pid
        assert ready["type"] == "ready"
        assert ready["rt_revision"].startswith("76d4e58b")
        assert ready["engine_build_id"]
        assert ready["model_profile"] == "rt-stream-0.1.0-byte-0-255-no-lf-v2"
        assert first_result.path == "first.sh"
        assert first_result.status.value == "checked"
        assert [item.kind for item in first_result.diagnostics] == [
            "heuristic_violation"
        ]
        assert "does not transform its input" in first_result.diagnostics[0].message
        assert first_result.model_coverage[0].command == "echo"
        assert first_result.model_coverage[1].model_source == "rt_extended_python"
        assert first_result.model_coverage[1].precision == "approximate"
        assert first_result.coverage_events[0].kind == "model_approximation"
        assert second_result.status.value == "checked"
        assert [item.kind for item in second_result.diagnostics] == [
            "heuristic_violation"
        ]
        assert "does not read from stdin" in second_result.diagnostics[0].message

    assert worker._process is not None
    assert worker._process.returncode == 0


def test_worker_rejects_a_stale_runtime_identity(tmp_path: Path) -> None:
    response = {
        "protocol_version": 1,
        "type": "ready",
        "tool_version": "0.1.0",
        "rt_revision": "old-revision",
        "engine_build_id": "old-build",
        "model_revision": "old-model",
        "model_profile": "old-profile",
        "java_version": "17.0.0",
    }
    command = [
        sys.executable,
        "-c",
        "import json; print(json.dumps(" + repr(response) + "))",
    ]

    with pytest.raises(WorkerProtocolError, match="runtime identity mismatch"):
        WorkerClient(java_home(), scratch_parent=tmp_path, command=command)


def test_concretization_permission_is_scoped_to_each_worker_request(
    tmp_path: Path,
) -> None:
    concrete = tmp_path / "records.txt"
    concrete.write_text("needle\nother\n", encoding="utf-8")
    script = tmp_path / "deploy.sh"
    script.write_text(
        '# @concretize INPUT : "records.txt"\ncat "$INPUT" | cat\n',
        encoding="utf-8",
    )

    with WorkerClient(java_home(), scratch_parent=tmp_path) as worker:
        enabled = worker.scan(
            script,
            tmp_path,
            engine_options={"concretize": True},
        )
        disabled = worker.scan(
            script,
            tmp_path,
            engine_options={"concretize": False},
        )

    assert enabled.environment_dependent is True
    assert any(
        event.kind == "assumed_context"
        and event.reason == "concretized_file"
        for event in enabled.coverage_events
    )
    assert disabled.environment_dependent is False
    assert any(
        event.kind == "concretization_unavailable"
        and event.reason == "disabled"
        for event in disabled.coverage_events
    )
