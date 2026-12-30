from __future__ import annotations

import json
import os
import sys
import textwrap
from pathlib import Path

import pytest

from rtcheck import __version__
from rtcheck.build_info import calculate_engine_build_id, read_runtime_manifest
from rtcheck.coordinator import WorkerClient, WorkerProtocolError, run_scan_plan
from rtcheck.limits import (
    MAX_PROTOCOL_LINE_BYTES,
    MAX_STDERR_CAPTURE_BYTES,
    MAX_STDERR_LINE_BYTES,
)
from rtcheck.result import ScanPlan
from rtcheck.runtime_env import locate_java_home
from rtcheck.runtime_env import locate_java_home


def fake_worker_command(mode: str) -> list[str]:
    manifest = read_runtime_manifest()
    ready = {
        "protocol_version": 1,
        "type": "ready",
        "tool_version": __version__,
        "rt_revision": manifest["rt"]["revision"],
        "engine_build_id": calculate_engine_build_id(manifest),
        "model_revision": manifest["rt"]["revision"],
        "model_profile": manifest["model_profile"]["id"],
        "java_version": "17.0.0",
    }
    source = textwrap.dedent(
        """
        import json
        import os
        import sys
        import time

        mode = sys.argv[2]
        if mode == "stderr":
            for _ in range(40):
                os.write(2, b"x" * 4095 + b"\\n")
            os.write(2, b"y" * 40960 + b"\\n")
        print(json.dumps(json.loads(sys.argv[1])), flush=True)
        for line in sys.stdin:
            request = json.loads(line)
            request_id = request["request_id"]
            if mode == "oom":
                os.write(2, b"java.lang.OutOfMemoryError: Java heap space\\n")
                time.sleep(0.05)
                sys.exit(23)
            if mode == "invalid-json":
                sys.stdout.write("{invalid json\\n")
                sys.stdout.flush()
                continue
            if mode == "truncated":
                sys.stdout.write("{\\\"protocol_version\\\":1")
                sys.stdout.flush()
                sys.exit(0)
            if mode == "oversized":
                response = {
                    "protocol_version": 1,
                    "type": "result",
                    "request_id": request_id,
                    "result": {"padding": "x" * (8 * 1024 * 1024 + 4096)},
                }
                sys.stdout.write(json.dumps(response) + "\\n")
                sys.stdout.flush()
                continue
            response = {
                "protocol_version": 1,
                "type": "result",
                "request_id": "wrong-id" if mode == "wrong-id" else request_id,
                "result": {
                    "path": "script.sh",
                    "status": "checked",
                    "pipelines_found": 1,
                    "pipelines_checked": 1,
                    "diagnostics": [],
                    "coverage_events": [],
                    "failure": None,
                    "environment_dependent": False,
                },
            }
            print(json.dumps(response), flush=True)
        """
    )
    return [sys.executable, "-c", source, json.dumps(ready), mode]


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("invalid-json", "protocol_error"),
        ("truncated", "protocol_error"),
        ("wrong-id", "protocol_error"),
        ("oversized", "resource_limit"),
        ("oom", "resource_limit"),
    ],
)
def test_invalid_or_oversized_worker_messages_have_stable_codes(
    tmp_path: Path,
    mode: str,
    code: str,
) -> None:
    script = tmp_path / "script.sh"
    script.write_text("echo test\n", encoding="utf-8")
    worker = WorkerClient(
        locate_java_home(),
        scratch_parent=tmp_path,
        command=fake_worker_command(mode),
    )

    try:
        with pytest.raises(WorkerProtocolError) as raised:
            worker.scan(script, tmp_path, timeout_seconds=5)
        assert raised.value.code == code
    finally:
        worker.abort()


def test_parent_rejects_an_oversized_request_before_writing(tmp_path: Path) -> None:
    worker = WorkerClient(
        locate_java_home(),
        scratch_parent=tmp_path,
        command=fake_worker_command("normal"),
    )
    try:
        with pytest.raises(WorkerProtocolError) as raised:
            worker._write_message({"padding": "x" * (MAX_PROTOCOL_LINE_BYTES + 1)})
        assert raised.value.code == "resource_limit"
    finally:
        worker.close()


def test_real_worker_rejects_an_oversized_input_line(tmp_path: Path) -> None:
    with WorkerClient(locate_java_home(), scratch_parent=tmp_path) as worker:
        assert worker._process is not None and worker._process.stdin is not None
        worker._process.stdin.write(b"x" * (MAX_PROTOCOL_LINE_BYTES + 1) + b"\n")
        worker._process.stdin.flush()

        response = worker._read_message(timeout_seconds=5)

    assert response["type"] == "error"
    assert response["code"] == "resource_limit"


def test_stderr_is_drained_and_retained_within_its_capture_budget(
    tmp_path: Path,
) -> None:
    script = tmp_path / "script.sh"
    script.write_text("echo test\n", encoding="utf-8")
    execution = run_scan_plan(
        ScanPlan(tmp_path, (script,)),
        worker_command=fake_worker_command("stderr"),
    )

    assert execution.worker_stderr_truncated is True
    assert all(
        len(line.encode("utf-8")) <= MAX_STDERR_LINE_BYTES
        for line in execution.worker_stderr
    )
    assert (
        sum(len(line.encode("utf-8")) for line in execution.worker_stderr)
        <= MAX_STDERR_CAPTURE_BYTES
    )


def test_real_worker_rejects_invalid_json_and_accepts_the_next_message(
    tmp_path: Path,
) -> None:
    script = tmp_path / "script.sh"
    script.write_text("echo abc | grep -F abc\n", encoding="utf-8")
    with WorkerClient(locate_java_home(), scratch_parent=tmp_path) as worker:
        assert worker._process is not None and worker._process.stdin is not None
        worker._process.stdin.write(b"{bad json\n")
        worker._process.stdin.flush()
        response = worker._read_message(timeout_seconds=5)
        assert response["type"] == "error"
        assert response["code"] == "protocol_error"
        result = worker.scan(script, tmp_path, timeout_seconds=5)
        assert result.status.value == "checked"
        assert [item.kind for item in result.diagnostics] == [
            "heuristic_violation"
        ]
        assert "does not transform its input" in result.diagnostics[0].message
        assert len(result.model_coverage) == 2
