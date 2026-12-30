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
        assert first_result.diagnostics == ()
        assert first_result.model_coverage[0].command == "echo"
        assert first_result.model_coverage[1].model_source == "rt_extended_python"
        assert first_result.model_coverage[1].precision == "approximate"
        assert first_result.coverage_events[0].kind == "model_approximation"
        assert second_result.status.value == "checked"
        assert second_result.diagnostics == ()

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
