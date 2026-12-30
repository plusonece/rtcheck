"""Parent-side client for the versioned RT worker protocol."""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from rtcheck import __version__
from rtcheck.build_info import calculate_engine_build_id, read_runtime_manifest
from rtcheck.limits import (
    MAX_PROTOCOL_LINE_BYTES,
    MAX_STDERR_CAPTURE_BYTES,
    MAX_STDERR_LINE_BYTES,
    MAX_MODEL_COVERAGE_RECORDS_PER_FILE,
)
from rtcheck.protocol import PROTOCOL_VERSION
from rtcheck.result import (
    CoverageEvent,
    EngineDiagnostic,
    FileFailure,
    FileStatus,
    RunError,
    CommandModelCoverage,
    ParsedOptionShape,
    ScanPlan,
    ScanReport,
    ScanResult,
)
from rtcheck.runtime_env import create_engine_environment, locate_java_home


class WorkerProtocolError(RuntimeError):
    """Raised when the worker cannot honor the versioned IPC contract."""

    def __init__(self, message: str, code: str = "protocol_error") -> None:
        super().__init__(message)
        self.code = code


class WorkerTimeoutError(WorkerProtocolError):
    """Raised when a worker misses a startup or request deadline."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="timeout")


class WorkerRequestError(WorkerProtocolError):
    """Raised when a healthy worker rejects one scan request."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"worker {code}: {message}", code=code)
        self.code = code


class ScanInterrupted(Exception):
    """Carries a handled process signal through the scan coordinator."""

    def __init__(self, signum: int) -> None:
        super().__init__(signal.Signals(signum).name)
        self.signum = signum


@dataclass(frozen=True)
class ScanExecution:
    report: ScanReport
    worker_pid: int | None
    worker_stderr: tuple[str, ...] = ()
    worker_stderr_truncated: bool = False
    worker_restarts: int = 0
    exit_code_override: int | None = None
    worker_startup_ms: float = 0.0


def run_scan_plan(
    plan: ScanPlan,
    timeout_seconds: float = 30,
    scan_timeout_seconds: float = 120,
    worker_command: Sequence[str] | None = None,
    concretize: bool = False,
) -> ScanExecution:
    """Scan files in order, restarting workers within one total deadline."""
    results: list[ScanResult] = []
    run_errors = list(plan.run_errors)
    worker_stderr: list[str] = []
    worker_stderr_truncated = False
    worker: WorkerClient | None = None
    first_worker_pid: int | None = None
    worker_restarts = 0
    worker_startup_ms = 0.0
    exit_code_override: int | None = None
    deadline = time.monotonic() + scan_timeout_seconds
    index = 0
    previous_handlers: dict[int, Any] = {}
    java_home: Path | None = None

    def stop_worker(abort: bool) -> None:
        nonlocal worker, worker_stderr_truncated
        if worker is None:
            return
        if abort:
            worker.abort()
        else:
            worker.close()
        worker_stderr.extend(worker.stderr_lines)
        worker_stderr_truncated = worker_stderr_truncated or worker.stderr_truncated
        worker = None

    def mark_scan_timeout(start_index: int) -> None:
        for pending_path in plan.paths[start_index:]:
            results.append(
                _failed_result(
                    pending_path,
                    plan.workspace,
                    "scan_timeout",
                    "total scan deadline expired",
                )
            )
        run_errors.append(
            RunError(code="scan_timeout", message="total scan deadline expired")
        )

    def mark_worker_unavailable(start_index: int, message: str) -> None:
        for pending_path in plan.paths[start_index:]:
            results.append(
                _failed_result(
                    pending_path,
                    plan.workspace,
                    "worker_unavailable",
                    message,
                )
            )
        run_errors.append(RunError(code="worker_unavailable", message=message))

    if not plan.paths:
        return ScanExecution(
            report=ScanReport(
                files=(),
                excluded_count=plan.excluded_count,
                run_errors=tuple(run_errors),
            ),
            worker_pid=None,
        )

    def handle_signal(signum: int, frame: Any) -> None:
        raise ScanInterrupted(signum)

    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[signum] = signal.signal(signum, handle_signal)
        try:
            java_home = locate_java_home()
        except (OSError, ValueError) as error:
            mark_worker_unavailable(0, str(error))

        while index < len(plan.paths) and java_home is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                mark_scan_timeout(index)
                break

            if worker is None:
                startup_timeout = min(timeout_seconds, remaining)
                startup_started = time.perf_counter()
                try:
                    worker = WorkerClient(
                        java_home,
                        startup_timeout_seconds=startup_timeout,
                        command=worker_command,
                    )
                except WorkerTimeoutError as error:
                    worker_startup_ms += (
                        time.perf_counter() - startup_started
                    ) * 1000
                    if deadline - time.monotonic() <= 0:
                        mark_scan_timeout(index)
                    else:
                        mark_worker_unavailable(index, str(error))
                    break
                except (OSError, ValueError, WorkerProtocolError) as error:
                    worker_startup_ms += (
                        time.perf_counter() - startup_started
                    ) * 1000
                    mark_worker_unavailable(index, str(error))
                    break
                worker_startup_ms += (time.perf_counter() - startup_started) * 1000
                if first_worker_pid is None:
                    first_worker_pid = worker.pid
                else:
                    worker_restarts += 1

            path = plan.paths[index]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stop_worker(abort=True)
                mark_scan_timeout(index)
                break

            try:
                result = worker.scan(
                    path,
                    plan.workspace,
                    engine_options={"concretize": concretize},
                    timeout_seconds=min(timeout_seconds, remaining),
                )
                results.append(result)
                index += 1
            except WorkerRequestError as error:
                results.append(
                    _failed_result(path, plan.workspace, error.code, str(error))
                )
                index += 1
            except WorkerTimeoutError as error:
                stop_worker(abort=True)
                if deadline - time.monotonic() <= 0:
                    mark_scan_timeout(index)
                    break
                results.append(
                    _failed_result(path, plan.workspace, "timeout", str(error))
                )
                index += 1
            except WorkerProtocolError as error:
                stop_worker(abort=True)
                message = str(error)
                run_errors.append(RunError(code=error.code, message=message))
                results.append(
                    _failed_result(path, plan.workspace, error.code, message)
                )
                index += 1
    except ScanInterrupted as interrupted:
        for signum in previous_handlers:
            signal.signal(signum, signal.SIG_IGN)
        stop_worker(abort=True)
        message = f"scan interrupted by {signal.Signals(interrupted.signum).name}"
        for pending_path in plan.paths[index:]:
            results.append(
                _failed_result(pending_path, plan.workspace, "interrupted", message)
            )
        run_errors.append(RunError(code="interrupted", message=message))
        exit_code_override = 130 if interrupted.signum == signal.SIGINT else 143
    finally:
        for signum in previous_handlers:
            signal.signal(signum, signal.SIG_IGN)
        if worker is not None:
            stop_worker(abort=False)
        for signum, previous_handler in previous_handlers.items():
            signal.signal(signum, previous_handler)

    return ScanExecution(
        report=ScanReport(
            files=tuple(results),
            excluded_count=plan.excluded_count,
            run_errors=tuple(run_errors),
        ),
        worker_pid=first_worker_pid,
        worker_stderr=tuple(worker_stderr),
        worker_stderr_truncated=worker_stderr_truncated,
        worker_restarts=worker_restarts,
        exit_code_override=exit_code_override,
        worker_startup_ms=worker_startup_ms,
    )


class WorkerClient:
    """Start one worker and make sequential scan requests to it."""

    def __init__(
        self,
        java_home: Path,
        scratch_parent: Path | None = None,
        command: Sequence[str] | None = None,
        startup_timeout_seconds: float = 30,
    ) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory(
            prefix="rtcheck-worker-",
            dir=scratch_parent,
        )
        self._process: subprocess.Popen[bytes] | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_lines: deque[str] = deque(
            maxlen=max(1, MAX_STDERR_CAPTURE_BYTES // MAX_STDERR_LINE_BYTES)
        )
        self._stderr_bytes = 0
        self._stderr_truncated = False
        self._stdout_buffer = bytearray()
        self._selector: selectors.BaseSelector | None = None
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
                bufsize=0,
                env=environment,
                start_new_session=(os.name == "posix"),
            )
            if self._process.stdout is None:
                raise WorkerProtocolError("worker output pipe was not created")
            self._selector = selectors.DefaultSelector()
            self._selector.register(self._process.stdout, selectors.EVENT_READ)
            self._stderr_thread = threading.Thread(
                target=self._drain_stderr,
                name="rtcheck-worker-stderr",
                daemon=True,
            )
            self._stderr_thread.start()
            self.ready = self._read_message(timeout_seconds=startup_timeout_seconds)
            self._validate_ready(self.ready)
        except Exception:
            self.abort()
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

    @property
    def stderr_truncated(self) -> bool:
        return self._stderr_truncated

    def scan(
        self,
        path: Path,
        workspace: Path,
        engine_options: dict[str, object] | None = None,
        timeout_seconds: float = 30,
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
        deadline = time.monotonic() + timeout_seconds
        self._write_message(message)
        try:
            response = self._read_message(deadline=deadline)
        except WorkerTimeoutError:
            self.abort()
            raise
        if response.get("request_id") != request_id:
            raise WorkerProtocolError(
                "worker returned a mismatched request_id", code="protocol_error"
            )
        if response.get("type") == "error":
            raise WorkerRequestError(
                str(response.get("code", "error")),
                str(response.get("message", "unknown worker error")),
            )
        if response.get("type") != "result":
            raise WorkerProtocolError(
                "worker returned an unexpected message type",
                code="protocol_error",
            )
        result = response.get("result")
        if not isinstance(result, dict):
            raise WorkerProtocolError(
                "worker result must be an object", code="protocol_error"
            )
        return _deserialize_result(result)

    def close(self) -> None:
        if self._closed:
            return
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
                self.abort()
                return
        self._finalize()

    def abort(self) -> None:
        """Kill and reap the worker process group immediately."""
        if self._closed:
            return
        process = self._process
        if process is not None and process.poll() is None:
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError:
                    process.kill()
            else:
                process.kill()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        self._finalize()

    def _finalize(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=2)
        if self._selector is not None:
            self._selector.close()
        if self._process is not None:
            for stream in (
                self._process.stdin,
                self._process.stdout,
                self._process.stderr,
            ):
                if stream is not None and not stream.closed:
                    stream.close()
        self._temporary_directory.cleanup()

    def _write_message(self, message: dict[str, object]) -> None:
        process = self._process
        if process is None or process.stdin is None or process.stdin.closed:
            raise WorkerProtocolError("worker input stream is unavailable")
        try:
            data = (
                json.dumps(message, ensure_ascii=False, separators=(",", ":"))
                + "\n"
            ).encode("utf-8")
            if len(data) - 1 > MAX_PROTOCOL_LINE_BYTES:
                raise WorkerProtocolError(
                    "worker request exceeds the protocol line limit",
                    code="resource_limit",
                )
            remaining = memoryview(data)
            while remaining:
                written = process.stdin.write(remaining)
                if written is None or written <= 0:
                    raise BrokenPipeError("worker input pipe closed")
                remaining = remaining[written:]
            process.stdin.flush()
        except (BrokenPipeError, OSError) as error:
            raise WorkerProtocolError(self._failure_message("worker input failed")) from error

    def _read_message(
        self,
        timeout_seconds: float | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        process = self._process
        if process is None or process.stdout is None or self._selector is None:
            raise WorkerProtocolError("worker output stream is unavailable")
        if deadline is None and timeout_seconds is not None:
            deadline = time.monotonic() + timeout_seconds

        while True:
            newline_index = self._stdout_buffer.find(b"\n")
            if newline_index >= 0:
                if newline_index > MAX_PROTOCOL_LINE_BYTES:
                    raise WorkerProtocolError(
                        "worker response exceeds the protocol line limit",
                        code="resource_limit",
                    )
                raw_line = bytes(self._stdout_buffer[:newline_index])
                del self._stdout_buffer[: newline_index + 1]
                try:
                    message = json.loads(raw_line.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError) as error:
                    raise WorkerProtocolError(
                        "worker emitted invalid JSON", code="protocol_error"
                    ) from error
                if not isinstance(message, dict):
                    raise WorkerProtocolError(
                        "worker message must be a JSON object",
                        code="protocol_error",
                    )
                if message.get("protocol_version") != PROTOCOL_VERSION:
                    raise WorkerProtocolError(
                        "worker protocol version mismatch", code="protocol_error"
                    )
                return message

            if len(self._stdout_buffer) > MAX_PROTOCOL_LINE_BYTES:
                raise WorkerProtocolError(
                    "worker response exceeds the protocol line limit",
                    code="resource_limit",
                )

            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise WorkerTimeoutError("worker response deadline expired")
            events = self._selector.select(remaining)
            if not events:
                raise WorkerTimeoutError("worker response deadline expired")
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                if self._stdout_buffer:
                    raise WorkerProtocolError(
                        "worker closed its output in the middle of a message",
                        code="protocol_error",
                    )
                if self._stderr_thread is not None:
                    self._stderr_thread.join(timeout=0.5)
                message = self._failure_message("worker closed its output")
                lowered = message.lower()
                failure_code = (
                    "resource_limit"
                    if "outofmemoryerror" in lowered or "java heap space" in lowered
                    else "worker_crash"
                )
                raise WorkerProtocolError(message, code=failure_code)
            self._stdout_buffer.extend(chunk)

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
        pending = bytearray()
        line_truncated = False
        while True:
            chunk = process.stderr.read(4096)
            if not chunk:
                break
            start = 0
            while start < len(chunk):
                newline_index = chunk.find(b"\n", start)
                end = len(chunk) if newline_index < 0 else newline_index
                part = chunk[start:end]
                remaining_line = max(0, MAX_STDERR_LINE_BYTES - len(pending))
                pending.extend(part[:remaining_line])
                if len(part) > remaining_line:
                    line_truncated = True
                if newline_index < 0:
                    break
                self._record_stderr_line(bytes(pending), line_truncated)
                pending.clear()
                line_truncated = False
                start = newline_index + 1
        if pending or line_truncated:
            self._record_stderr_line(bytes(pending), line_truncated)

    def _record_stderr_line(self, line: bytes, truncated: bool) -> None:
        available = MAX_STDERR_CAPTURE_BYTES - self._stderr_bytes
        if available <= 0:
            self._stderr_truncated = True
            return
        stored = line[:available]
        self._stderr_lines.append(stored.decode("utf-8", errors="replace"))
        self._stderr_bytes += len(stored)
        if truncated or len(stored) < len(line):
            self._stderr_truncated = True

    def _failure_message(self, fallback: str) -> str:
        if self._stderr_lines:
            return f"{fallback}: {' | '.join(self._stderr_lines)}"
        return fallback


def _deserialize_result(data: dict[str, Any]) -> ScanResult:
    try:
        model_coverage_data = data.get("model_coverage", [])
        model_coverage_omitted = data.get("model_coverage_omitted", 0)
        if (
            not isinstance(model_coverage_data, list)
            or len(model_coverage_data) > MAX_MODEL_COVERAGE_RECORDS_PER_FILE
            or type(model_coverage_omitted) is not int
            or model_coverage_omitted < 0
        ):
            raise TypeError("model coverage exceeds its protocol bounds")
        diagnostics = tuple(
            EngineDiagnostic(
                **{
                    **item,
                    "evidence_limits": tuple(item.get("evidence_limits", ())),
                }
            )
            for item in data["diagnostics"]
        )
        events = tuple(CoverageEvent(**item) for item in data["coverage_events"])
        model_coverage = tuple(
            CommandModelCoverage(
                **{
                    **item,
                    "parsed_options": tuple(
                        ParsedOptionShape(**option)
                        for option in item.get("parsed_options", ())
                    ),
                    "operand_shapes": tuple(item.get("operand_shapes", ())),
                }
            )
            for item in data.get("model_coverage", ())
        )
        failure_data = data["failure"]
        failure = FileFailure(**failure_data) if failure_data is not None else None
        return ScanResult(
            path=data["path"],
            status=FileStatus(data["status"]),
            pipelines_found=data["pipelines_found"],
            pipelines_checked=data["pipelines_checked"],
            diagnostics=diagnostics,
            coverage_events=events,
            model_coverage=model_coverage,
            model_coverage_omitted=model_coverage_omitted,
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
