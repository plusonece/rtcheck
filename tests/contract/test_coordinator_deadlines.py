from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from rtcheck import __version__
from rtcheck.build_info import calculate_engine_build_id, read_runtime_manifest
from rtcheck.coordinator import run_scan_plan
from rtcheck.result import FileStatus, ScanPlan


def fake_worker_command(
    mode: str,
    delay: float = 0,
    started_path: Path | None = None,
) -> list[str]:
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
        import sys
        import time
        from pathlib import Path

        ready = json.loads(sys.argv[1])
        mode = sys.argv[2]
        delay = float(sys.argv[3])
        started_path = sys.argv[4]
        print(json.dumps(ready), flush=True)
        for line in sys.stdin:
            message = json.loads(line)
            path = Path(message["absolute_path"])
            if mode == "crash" and path.name == "crash.sh":
                sys.exit(23)
            if mode == "slow" and path.name == "slow.sh":
                if started_path:
                    Path(started_path).write_text("started", encoding="utf-8")
                time.sleep(delay)
            workspace = Path(message["workspace"])
            result = {
                "path": path.relative_to(workspace).as_posix(),
                "status": "checked",
                "pipelines_found": 1,
                "pipelines_checked": 1,
                "diagnostics": [],
                "coverage_events": [],
                "failure": None,
                "environment_dependent": False,
            }
            print(json.dumps({
                "protocol_version": 1,
                "type": "result",
                "request_id": message["request_id"],
                "result": result,
            }), flush=True)
        """
    )
    return [
        sys.executable,
        "-c",
        source,
        json.dumps(ready),
        mode,
        str(delay),
        str(started_path or ""),
    ]


def test_per_file_timeout_restarts_worker_for_remaining_files(tmp_path: Path) -> None:
    slow = tmp_path / "slow.sh"
    slow.write_text("echo slow\n", encoding="utf-8")
    fast = tmp_path / "fast.sh"
    fast.write_text("echo fast\n", encoding="utf-8")

    execution = run_scan_plan(
        ScanPlan(tmp_path, (slow, fast)),
        timeout_seconds=0.8,
        scan_timeout_seconds=5,
        worker_command=fake_worker_command("slow", delay=1.5),
    )

    assert [result.status for result in execution.report.files] == [
        FileStatus.FAILED,
        FileStatus.CHECKED,
    ]
    assert execution.report.files[0].failure is not None
    assert execution.report.files[0].failure.code == "timeout"
    assert execution.worker_restarts == 1
    assert execution.report.run_errors == ()


def test_worker_crash_preserves_prior_results_and_scans_later_files(
    tmp_path: Path,
) -> None:
    before = tmp_path / "before.sh"
    before.write_text("echo before\n", encoding="utf-8")
    crash = tmp_path / "crash.sh"
    crash.write_text("echo crash\n", encoding="utf-8")
    after = tmp_path / "after.sh"
    after.write_text("echo after\n", encoding="utf-8")

    execution = run_scan_plan(
        ScanPlan(tmp_path, (before, crash, after)),
        worker_command=fake_worker_command("crash"),
    )

    assert [result.status for result in execution.report.files] == [
        FileStatus.CHECKED,
        FileStatus.FAILED,
        FileStatus.CHECKED,
    ]
    assert execution.report.files[1].failure is not None
    assert execution.report.files[1].failure.code == "worker_crash"
    assert execution.worker_restarts == 1
    assert execution.report.files[0].path == "before.sh"
    assert execution.report.files[2].path == "after.sh"


def test_total_deadline_marks_current_and_pending_files_but_keeps_prior_results(
    tmp_path: Path,
) -> None:
    before = tmp_path / "before.sh"
    before.write_text("echo before\n", encoding="utf-8")
    slow = tmp_path / "slow.sh"
    slow.write_text("echo slow\n", encoding="utf-8")
    pending = tmp_path / "pending.sh"
    pending.write_text("echo pending\n", encoding="utf-8")

    execution = run_scan_plan(
        ScanPlan(tmp_path, (before, slow, pending)),
        timeout_seconds=2,
        scan_timeout_seconds=0.8,
        worker_command=fake_worker_command("slow", delay=2),
    )

    assert [result.status for result in execution.report.files] == [
        FileStatus.CHECKED,
        FileStatus.FAILED,
        FileStatus.FAILED,
    ]
    assert execution.report.files[1].failure is not None
    assert execution.report.files[1].failure.code == "scan_timeout"
    assert execution.report.files[2].failure is not None
    assert execution.report.files[2].failure.code == "scan_timeout"
    assert execution.report.run_errors[0].code == "scan_timeout"


def test_worker_startup_timeout_marks_waiting_files_unavailable(tmp_path: Path) -> None:
    script = tmp_path / "waiting.sh"
    script.write_text("echo waiting\n", encoding="utf-8")
    command = [sys.executable, "-c", "import time; time.sleep(10)"]

    execution = run_scan_plan(
        ScanPlan(tmp_path, (script,)),
        timeout_seconds=0.2,
        scan_timeout_seconds=2,
        worker_command=command,
    )

    assert len(execution.report.files) == 1
    assert execution.report.files[0].failure is not None
    assert execution.report.files[0].failure.code == "worker_unavailable"
    assert execution.report.run_errors[0].code == "worker_unavailable"
    assert execution.worker_startup_ms > 0


@pytest.mark.parametrize(
    ("signum", "expected_exit"),
    [(signal.SIGINT, 130), (signal.SIGTERM, 143)],
)
def test_signals_return_shell_exit_codes_and_reap_the_worker_process(
    tmp_path: Path,
    signum: signal.Signals,
    expected_exit: int,
) -> None:
    started = tmp_path / "worker-started"
    script = tmp_path / "slow.sh"
    script.write_text("echo slow\n", encoding="utf-8")
    child_source = textwrap.dedent(
        """
        import json
        import os
        import signal
        import sys
        import threading
        import time
        from pathlib import Path

        from rtcheck.coordinator import run_scan_plan
        from rtcheck.result import ScanPlan

        root = Path(sys.argv[1])
        marker = Path(sys.argv[2])
        command = json.loads(sys.argv[3])
        def send_signal_after_request():
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if marker.exists():
                    os.kill(os.getpid(), int(sys.argv[4]))
                    return
                time.sleep(0.01)
        timer = threading.Thread(target=send_signal_after_request)
        timer.start()
        execution = run_scan_plan(
            ScanPlan(root, (root / "slow.sh",)),
            timeout_seconds=5,
            scan_timeout_seconds=5,
            worker_command=command,
        )
        timer.join()
        try:
            os.kill(execution.worker_pid, 0)
            worker_alive = True
        except ProcessLookupError:
            worker_alive = False
        print(json.dumps({
            "exit_code_override": execution.exit_code_override,
            "status": execution.report.files[0].status.value,
            "failure": execution.report.files[0].failure.code,
            "run_error": execution.report.run_errors[0].code,
            "worker_alive": worker_alive,
        }))
        """
    )
    command = fake_worker_command("slow", delay=10, started_path=started)

    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            child_source,
            str(tmp_path),
            str(started),
            json.dumps(command),
            str(signum),
        ],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    result = json.loads(completed.stdout)
    assert result == {
        "exit_code_override": expected_exit,
        "status": "failed",
        "failure": "interrupted",
        "run_error": "interrupted",
        "worker_alive": False,
    }
