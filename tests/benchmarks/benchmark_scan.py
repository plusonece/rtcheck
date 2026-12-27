#!/usr/bin/env python3
"""Measure file discovery, RT worker startup, and sequential scan throughput."""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rtcheck import __version__
from rtcheck.build_info import calculate_engine_build_id, read_runtime_manifest
from rtcheck.config import load_effective_config
from rtcheck.coordinator import run_scan_plan
from rtcheck.discovery import create_scan_plan
from rtcheck.runtime_env import locate_java_home


def positive_integer(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


class ProcessTreeRssSampler:
    def __init__(self, root_pid: int, interval_seconds: float = 0.01) -> None:
        self._root_pid = root_pid
        self._interval_seconds = interval_seconds
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._peak_bytes = 0
        self._thread = threading.Thread(
            target=self._sample_until_stopped,
            name="rtcheck-benchmark-rss",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> int:
        self._sample()
        self._stop.set()
        self._thread.join(timeout=1)
        return self._peak_bytes

    def _sample_until_stopped(self) -> None:
        while not self._stop.wait(self._interval_seconds):
            self._sample()

    def _sample(self) -> None:
        current = _process_tree_rss(self._root_pid)
        with self._lock:
            self._peak_bytes = max(self._peak_bytes, current)


def _process_tree_rss(root_pid: int) -> int:
    pending = [root_pid]
    seen: set[int] = set()
    total = 0
    while pending:
        process_id = pending.pop()
        if process_id in seen:
            continue
        seen.add(process_id)
        status_path = Path(f"/proc/{process_id}/status")
        children_path = Path(f"/proc/{process_id}/task/{process_id}/children")
        try:
            for line in status_path.read_text(encoding="ascii").splitlines():
                if line.startswith("VmRSS:"):
                    total += int(line.split()[1]) * 1024
                    break
            child_ids = children_path.read_text(encoding="ascii").split()
            pending.extend(int(child_id) for child_id in child_ids)
        except (FileNotFoundError, PermissionError, ValueError, OSError):
            continue
    return total


def _java_version() -> str:
    java = locate_java_home() / "bin" / "java"
    completed = subprocess.run(
        [str(java), "-version"],
        capture_output=True,
        check=False,
        text=True,
    )
    output = completed.stderr + completed.stdout
    match = re.search(r'version "([^"]+)', output)
    if completed.returncode != 0 or match is None:
        raise RuntimeError("cannot read the active Java version")
    return match.group(1)


def _measure_run(
    file_count: int,
    timeout_seconds: int,
    scan_timeout_seconds: int,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="rtcheck-perf-") as temporary:
        workspace = Path(temporary)
        scripts = workspace / "scripts"
        scripts.mkdir()
        for index in range(file_count):
            path = scripts / f"pipeline-{index:05d}.sh"
            path.write_text(
                f"echo record-{index} | echo normalized-{index}\n",
                encoding="utf-8",
            )

        discovery_started = time.perf_counter()
        resolved_config = load_effective_config(workspace)
        plan = create_scan_plan(["scripts"], workspace, resolved_config)
        discovery_ms = (time.perf_counter() - discovery_started) * 1000
        if len(plan.paths) != file_count:
            raise RuntimeError(
                f"expected {file_count} benchmark files, discovered {len(plan.paths)}"
            )

        sampler = ProcessTreeRssSampler(os.getpid())
        sampler.start()
        scan_started = time.perf_counter()
        try:
            execution = run_scan_plan(
                plan,
                timeout_seconds=timeout_seconds,
                scan_timeout_seconds=scan_timeout_seconds,
            )
            coordinator_ms = (time.perf_counter() - scan_started) * 1000
        finally:
            peak_rss_bytes = sampler.stop()
        checked_pipelines = sum(
            result.pipelines_checked or 0 for result in execution.report.files
        )
        failure_codes = [
            result.failure.code
            for result in execution.report.files
            if result.failure is not None
        ]
        timeouts = sum(
            code in {"timeout", "scan_timeout"} for code in failure_codes
        )
        worker_crashes = sum(code == "worker_crash" for code in failure_codes)
        failed_files = len(failure_codes)
        scan_ms = max(0.0, coordinator_ms - execution.worker_startup_ms)
        return {
            "files": file_count,
            "discovery_ms": discovery_ms,
            "worker_ready_ms": execution.worker_startup_ms,
            "analysis_ms": scan_ms,
            "end_to_end_ms": discovery_ms + coordinator_ms,
            "checked_pipelines": checked_pipelines,
            "peak_rss_bytes": peak_rss_bytes,
            "worker_restarts": execution.worker_restarts,
            "worker_crashes": worker_crashes,
            "failed_files": failed_files,
            "timeouts": timeouts,
        }


def _percentile(values: list[float], percentile: float) -> float:
    ordered = sorted(values)
    index = max(0, math.ceil(percentile * len(ordered)) - 1)
    return ordered[index]


def _summarize_runs(
    file_count: int,
    runs: list[dict[str, Any]],
    typical: bool,
) -> dict[str, Any]:
    metric_names = (
        "discovery_ms",
        "worker_ready_ms",
        "analysis_ms",
        "end_to_end_ms",
    )
    metrics = {
        metric: {
            "p50": statistics.median([run[metric] for run in runs]),
            "p95": _percentile([run[metric] for run in runs], 0.95),
        }
        for metric in metric_names
    }
    return {
        "files": file_count,
        "typical_commit_sample": typical,
        "repetitions": len(runs),
        "timings_ms": metrics,
        "peak_rss_bytes_max": max(run["peak_rss_bytes"] for run in runs),
        "checked_pipelines_min": min(run["checked_pipelines"] for run in runs),
        "worker_restarts_total": sum(run["worker_restarts"] for run in runs),
        "worker_crashes_total": sum(run["worker_crashes"] for run in runs),
        "failed_files_total": sum(run["failed_files"] for run in runs),
        "timeouts_total": sum(run["timeouts"] for run in runs),
        "runs": runs,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--counts",
        nargs="+",
        type=positive_integer,
        default=[1, 100, 1000],
    )
    parser.add_argument("--typical-count", type=positive_integer, default=20)
    parser.add_argument("--repetitions", type=positive_integer, default=3)
    parser.add_argument("--timeout", type=positive_integer, default=30)
    parser.add_argument("--scan-timeout", type=positive_integer, default=120)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    if platform.system() != "Linux" or platform.machine() != "x86_64":
        parser.error("the initial baseline is defined for Linux x86-64")
    if sys.version_info[:2] != (3, 12):
        parser.error("the initial baseline is defined for Python 3.12")

    counts = list(dict.fromkeys([*args.counts, args.typical_count]))
    summaries = []
    for file_count in counts:
        runs = [
            _measure_run(file_count, args.timeout, args.scan_timeout)
            for _ in range(args.repetitions)
        ]
        summaries.append(
            _summarize_runs(file_count, runs, file_count == args.typical_count)
        )

    manifest = read_runtime_manifest()
    source_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        capture_output=True,
        check=False,
        text=True,
    )
    source_status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        capture_output=True,
        check=False,
        text=True,
    )
    output = {
        "schema_version": 1,
        "measured_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_commit": (
            source_commit.stdout.strip() if source_commit.returncode == 0 else None
        ),
        "source_dirty": bool(source_status.stdout.strip()),
        "platform": {
            "system": platform.system(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "java": _java_version(),
            "logical_cpus": os.cpu_count(),
        },
        "engine": {
            "rt_revision": manifest["rt"]["revision"],
            "engine_build_id": calculate_engine_build_id(manifest),
            "model_profile": manifest["model_profile"]["id"],
        },
        "method": {
            "execution_path": "discovery + run_scan_plan + isolated RT worker",
            "repetitions": args.repetitions,
            "per_file_timeout_seconds": args.timeout,
            "scan_timeout_seconds": args.scan_timeout,
            "memory_sampling_interval_ms": 10,
            "script_template": "echo record-N | echo normalized-N",
        },
        "samples": summaries,
    }
    serialized = (
        json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialized, encoding="utf-8")
        print(f"Benchmark written to {args.output}")
    else:
        print(serialized, end="")
    incomplete = any(
        summary["checked_pipelines_min"] < summary["files"]
        or summary["failed_files_total"] > 0
        or summary["timeouts_total"] > 0
        for summary in summaries
    )
    if incomplete:
        print(
            "benchmark failed: one or more generated files were not fully checked",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
