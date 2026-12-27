"""Initial human-readable and JSON renderers for RTCheck scan reports."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from rtcheck import __version__
from rtcheck.build_info import calculate_engine_build_id, read_runtime_manifest
from rtcheck.config import EffectiveConfig
from rtcheck.policy import visible_diagnostics
from rtcheck.result import FileStatus, ScanReport


def render_text(report: ScanReport, config: EffectiveConfig, exit_code: int) -> str:
    summary = _summary(report)
    lines = [
        f"RTCheck scanned {summary['selected']} file(s); "
        f"{summary['pipelines_checked']} pipeline(s) fully checked."
    ]
    for result in report.files:
        for diagnostic, rule_id, severity in visible_diagnostics(
            result.diagnostics, config
        ):
            location = result.path
            if diagnostic.line is not None:
                location += f":{diagnostic.line}"
            rule = f" {rule_id}" if rule_id else ""
            lines.append(f"{location}: {severity}{rule}: {diagnostic.message}")
            if diagnostic.witness is not None:
                lines.append(f"  counterexample: {diagnostic.witness!r}")
        for event in result.coverage_events:
            location = result.path
            if event.line is not None:
                location += f":{event.line}"
            message = event.message or event.kind
            lines.append(f"{location}: partial analysis ({event.kind}): {message}")
        if result.failure is not None:
            lines.append(
                f"{result.path}: failed ({result.failure.code}): "
                f"{result.failure.message}"
            )
    for error in report.run_errors:
        location = f" {error.path}" if error.path else ""
        lines.append(f"rtcheck: {error.code}{location}: {error.message}")
    lines.append(f"Exit code: {exit_code}")
    return "\n".join(lines) + "\n"


def render_json(
    report: ScanReport,
    config: EffectiveConfig,
    workspace: Path,
    config_source: Path | None,
    exit_code: int,
) -> str:
    manifest = read_runtime_manifest()
    files = []
    for result in report.files:
        diagnostics = []
        for diagnostic, rule_id, severity in visible_diagnostics(
            result.diagnostics, config
        ):
            diagnostics.append(
                {
                    "rule_id": rule_id,
                    "kind": diagnostic.kind,
                    "severity": severity,
                    "command": diagnostic.command,
                    "command_index": diagnostic.command_index,
                    "line": diagnostic.line,
                    "column": None,
                    "message": diagnostic.message,
                    "actual_type": diagnostic.actual_type,
                    "expected_type": diagnostic.expected_type,
                    "witness": diagnostic.witness,
                }
            )
        files.append(
            {
                "path": result.path,
                "status": result.status.value,
                "pipelines_found": result.pipelines_found,
                "pipelines_checked": result.pipelines_checked,
                "diagnostics": diagnostics,
                "coverage_events": [
                    {
                        "kind": event.kind,
                        "line": event.line,
                        "command": event.command,
                        "message": event.message,
                    }
                    for event in result.coverage_events
                ],
                "failure": (
                    {
                        "code": result.failure.code,
                        "message": result.failure.message,
                    }
                    if result.failure
                    else None
                ),
                "environment_dependent": result.environment_dependent,
            }
        )

    source = None
    if config_source is not None:
        try:
            source = config_source.resolve().relative_to(workspace.resolve()).as_posix()
        except ValueError:
            source = config_source.resolve().as_posix()

    output: dict[str, Any] = {
        "schema_version": 0,
        "tool": {
            "name": "rtcheck",
            "version": __version__,
            "rt_revision": manifest["rt"]["revision"],
            "engine_build_id": calculate_engine_build_id(manifest),
            "model_revision": manifest["rt"]["revision"],
            "model_profile": manifest["model_profile"]["id"],
        },
        "config_source": source,
        "effective_config": {
            "exclude": list(config.exclude),
            "fail_on": config.fail_on,
            "fail_on_incomplete": config.fail_on_incomplete,
            "require_checked_pipeline": config.require_checked_pipeline,
            "concretize": config.concretize,
            "timeout_seconds": config.timeout_seconds,
            "scan_timeout_seconds": config.scan_timeout_seconds,
            "rules": config.rules_dict(),
        },
        "files": files,
        "run_errors": [
            {"code": error.code, "message": error.message, "path": error.path}
            for error in report.run_errors
        ],
        "summary": _summary(report),
        "exit_code": exit_code,
    }
    return json.dumps(output, ensure_ascii=False, separators=(",", ":")) + "\n"


def render_config_error_json(message: str, exit_code: int = 2) -> str:
    output = {
        "schema_version": 0,
        "files": [],
        "run_errors": [
            {"code": "config_error", "message": message, "path": None}
        ],
        "exit_code": exit_code,
    }
    return json.dumps(output, ensure_ascii=False, separators=(",", ":")) + "\n"


def _summary(report: ScanReport) -> dict[str, int]:
    counts = Counter(result.status.value for result in report.files)
    return {
        "selected": len(report.files),
        "excluded": report.excluded_count,
        "checked": counts[FileStatus.CHECKED.value],
        "partial": counts[FileStatus.PARTIAL.value],
        "no_pipeline": counts[FileStatus.NO_PIPELINE.value],
        "failed": counts[FileStatus.FAILED.value],
        "pipelines_found": sum(
            result.pipelines_found or 0 for result in report.files
        ),
        "pipelines_checked": sum(
            result.pipelines_checked or 0 for result in report.files
        ),
    }
