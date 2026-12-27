"""Parent-side client for the versioned RT worker protocol."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from rtcheck import __version__
from rtcheck.build_info import calculate_engine_build_id, read_runtime_manifest
from rtcheck.protocol import PROTOCOL_VERSION
from rtcheck.result import (
    CoverageEvent,
    EngineDiagnostic,
    FileFailure,
    FileStatus,
    RunError,
    ScanPlan,
    ScanReport,
    ScanResult,
)
from rtcheck.runtime_env import create_engine_environment, locate_java_home


class WorkerProtocolError(RuntimeError):
    """Raised when the worker cannot honor the versioned IPC contract."""


@dataclass(frozen=True)
class ScanExecution:
    report: ScanReport
    worker_pid: int | None
    worker_stderr: tuple[str, ...] = ()


def run_scan_plan(plan: ScanPlan) -> ScanExecution:
    """Scan files in input order through one worker process."""
    results: list[ScanResult] = []
    run_errors = list(plan.run_errors)
    if not plan.paths:
        return ScanExecution(
            report=ScanReport(
                files=(),
                excluded_count=plan.excluded_count,
                run_errors=tuple(run_errors),
            ),
            worker_pid=None,
        )

    try:
        java_home = locate_java_home()
        worker = WorkerClient(java_home)
    except (OSError, ValueError, WorkerProtocolError) as error:
        message = str(error)
        run_errors.append(RunError(code="worker_unavailable", message=message))
        results.extend(
            _failed_result(path, plan.workspace, "worker_unavailable", message)
            for path in plan.paths
        )
        return ScanExecution(
            report=ScanReport(
                files=tuple(results),
                excluded_count=plan.excluded_count,
                run_errors=tuple(run_errors),
            ),
            worker_pid=None,
        )

    worker_pid = worker.pid
    with worker:
        for index, path in enumerate(plan.paths):
            try:
                results.append(
                    worker.scan(
                        path,
                        plan.workspace,
                        engine_options={"concretize": False},
                    )
                )
            except WorkerProtocolError as error:
                message = str(error)
                run_errors.append(RunError(code="worker_unavailable", message=message))
                results.append(
                    _failed_result(path, plan.workspace, "worker_crash", message)
                )
                results.extend(
                    _failed_result(
                        pending_path,
                        plan.workspace,
                        "worker_unavailable",
                        "worker stopped before this file was scanned",
                    )
                    for pending_path in plan.paths[index + 1 :]
                )
                break

    return ScanExecution(
        report=ScanReport(
            files=tuple(results),
            excluded_count=plan.excluded_count,
            run_errors=tuple(run_errors),
        ),
        worker_pid=worker_pid,
        worker_stderr=worker.stderr_lines,
    )


class WorkerClient:
    """Start one worker and make sequential scan requests to it."""

    def __init__(
        self,
        java_home: Path,
        scratch_parent: Path | None = None,
        command: Sequence[str] | None = None,
    ) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory(
            prefix="rtcheck-worker-",
            dir=scratch_parent,
        )
        self._process: subprocess.Popen[str] | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_lines: deque[str] = deque(maxlen=100)
        self._closed = False
        default_command = [sys.executable, "-I", "-m", "rtcheck.worker"]
        try:
            environment = create_engine_environment(
                Path(self._temporary_directory.name), java_home
            )
            self._process = subprocess.Popen(
                list(command or default_command),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=environment,
            )
            self._stderr_thread = threading.Thread(
                target=self._drain_stderr,
                name="rtcheck-worker-stderr",
                daemon=True,
            )
            self._stderr_thread.start()
            self.ready = self._read_message()
            self._validate_ready(self.ready)
        except Exception:
            self.close()
            raise

    @property
    def pid(self) -> int:
        if self._process is None or self._process.pid is None:
            raise WorkerProtocolError("worker process was not started")
        return self._process.pid

    def __enter__(self) -> WorkerClient:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    @property
    def stderr_lines(self) -> tuple[str, ...]:
        return tuple(self._stderr_lines)

    def scan(
        self,
        path: Path,
        workspace: Path,
        engine_options: dict[str, object] | None = None,
    ) -> ScanResult:
        request_id = uuid.uuid4().hex
        message = {
            "protocol_version": PROTOCOL_VERSION,
            "type": "scan",
            "request_id": request_id,
            "absolute_path": str(path.resolve()),
            "workspace": str(workspace.resolve()),
            "engine_options": engine_options or {"concretize": False},
        }
        self._write_message(message)
        response = self._read_message()
        if response.get("request_id") != request_id:
            raise WorkerProtocolError("worker returned a mismatched request_id")
        if response.get("type") == "error":
            raise WorkerProtocolError(
                f"worker {response.get('code', 'error')}: "
                f"{response.get('message', 'unknown worker error')}"
            )
        if response.get("type") != "result":
            raise WorkerProtocolError("worker returned an unexpected message type")
        result = response.get("result")
        if not isinstance(result, dict):
            raise WorkerProtocolError("worker result must be an object")
        return _deserialize_result(result)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        process = self._process
        if process is not None:
            if process.stdin is not None and not process.stdin.closed:
                try:
                    process.stdin.close()
                except OSError:
                    pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=2)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
        self._temporary_directory.cleanup()

    def _write_message(self, message: dict[str, object]) -> None:
        process = self._process
        if process is None or process.stdin is None or process.stdin.closed:
            raise WorkerProtocolError("worker input stream is unavailable")
        try:
            process.stdin.write(
                json.dumps(message, ensure_ascii=False, separators=(",", ":"))
                + "\n"
            )
            process.stdin.flush()
        except (BrokenPipeError, OSError) as error:
            raise WorkerProtocolError(self._failure_message("worker input failed")) from error

    def _read_message(self) -> dict[str, Any]:
        process = self._process
        if process is None or process.stdout is None:
            raise WorkerProtocolError("worker output stream is unavailable")
        line = process.stdout.readline()
        if not line:
            raise WorkerProtocolError(self._failure_message("worker closed its output"))
        try:
            message = json.loads(line)
        except json.JSONDecodeError as error:
            raise WorkerProtocolError("worker emitted invalid JSON") from error
        if not isinstance(message, dict):
            raise WorkerProtocolError("worker message must be a JSON object")
        if message.get("protocol_version") != PROTOCOL_VERSION:
            raise WorkerProtocolError("worker protocol version mismatch")
        return message

    def _validate_ready(self, message: dict[str, Any]) -> None:
        if message.get("type") != "ready":
            raise WorkerProtocolError("worker did not send a ready message")
        manifest = read_runtime_manifest()
        expected = {
            "tool_version": __version__,
            "rt_revision": manifest["rt"]["revision"],
            "engine_build_id": calculate_engine_build_id(manifest),
            "model_revision": manifest["rt"]["revision"],
            "model_profile": manifest["model_profile"]["id"],
        }
        mismatches = [
            key for key, value in expected.items() if message.get(key) != value
        ]
        java_version = message.get("java_version")
        if not isinstance(java_version, str):
            mismatches.append("java_version")
        else:
            try:
                java_major = int(java_version.split(".", 1)[0])
            except ValueError:
                mismatches.append("java_version")
            else:
                if java_major < manifest["runtime"]["java_minimum"]:
                    mismatches.append("java_version")
        if mismatches:
            names = ", ".join(mismatches)
            raise WorkerProtocolError(f"worker runtime identity mismatch: {names}")

    def _drain_stderr(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        for line in process.stderr:
            self._stderr_lines.append(line.rstrip("\r\n")[:4096])

    def _failure_message(self, fallback: str) -> str:
        if self._stderr_lines:
            return f"{fallback}: {' | '.join(self._stderr_lines)}"
        return fallback


def _deserialize_result(data: dict[str, Any]) -> ScanResult:
    try:
        diagnostics = tuple(EngineDiagnostic(**item) for item in data["diagnostics"])
        events = tuple(CoverageEvent(**item) for item in data["coverage_events"])
        failure_data = data["failure"]
        failure = FileFailure(**failure_data) if failure_data is not None else None
        return ScanResult(
            path=data["path"],
            status=FileStatus(data["status"]),
            pipelines_found=data["pipelines_found"],
            pipelines_checked=data["pipelines_checked"],
            diagnostics=diagnostics,
            coverage_events=events,
            failure=failure,
            environment_dependent=data["environment_dependent"],
        )
    except (KeyError, TypeError, ValueError) as error:
        raise WorkerProtocolError("worker result does not match the protocol") from error


def _failed_result(
    path: Path,
    workspace: Path,
    code: str,
    message: str,
) -> ScanResult:
    resolved_path = path.resolve()
    try:
        display_path = resolved_path.relative_to(workspace).as_posix()
    except ValueError:
        display_path = resolved_path.as_posix()
    return ScanResult(
        path=display_path,
        status=FileStatus.FAILED,
        pipelines_found=None,
        pipelines_checked=None,
        failure=FileFailure(code=code, message=message),
    )
