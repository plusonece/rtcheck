"""Stable text, JSON, and GitHub renderers for RTCheck scan reports."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Any

from rtcheck import __version__
from rtcheck.build_info import calculate_engine_build_id, read_runtime_manifest
from rtcheck.config import EffectiveConfig
from rtcheck.policy import visible_diagnostics
from rtcheck.result import FileStatus, ScanReport


MAX_GITHUB_ANNOTATIONS = 1000


def render_text(report: ScanReport, config: EffectiveConfig, exit_code: int) -> str:
    summary = _summary(report)
    lines = [
        f"RTCheck scanned {summary['selected']} file(s); "
        f"{summary['pipelines_checked']} pipeline(s) fully checked."
    ]
    model_summary = summary["model_coverage"]
    lines.append(
        "Command models: "
        f"{model_summary['models_present']} present; "
        f"{model_summary['invocations_supported']} invocation shape(s) verified; "
        f"{model_summary['exact']} exact, "
        f"{model_summary['approximate']} approximate, "
        f"{model_summary['unverified']} unverified."
    )
    if model_summary["omitted"]:
        lines.append(
            f"Command model detail omitted for {model_summary['omitted']} invocation(s)."
        )
    for result in report.files:
        for diagnostic, rule_id, severity in visible_diagnostics(
            result.diagnostics, config
        ):
            location = _terminal_safe(result.path)
            if diagnostic.line is not None:
                location += f":{diagnostic.line}"
                if diagnostic.column is not None:
                    location += f":{diagnostic.column}"
            rule = f" {rule_id}" if rule_id else ""
            evidence = f" [{diagnostic.evidence}]"
            if diagnostic.evidence_limits:
                evidence += (
                    " limits=" + ",".join(diagnostic.evidence_limits)
                )
            lines.append(
                f"{location}: {severity}{rule}{evidence}: "
                f"{_terminal_safe(diagnostic.message)}"
            )
            if diagnostic.witness is not None:
                lines.append(f"  counterexample: {diagnostic.witness!r}")
        for event in result.coverage_events:
            location = _terminal_safe(result.path)
            if event.line is not None:
                location += f":{event.line}"
            message = _terminal_safe(event.message or event.kind)
            category = (
                "model approximation"
                if event.kind == "model_approximation"
                else "partial analysis"
            )
            count = (
                f" ({event.occurrences} occurrences)"
                if event.occurrences > 1
                else ""
            )
            lines.append(
                f"{location}: {category} ({event.kind}){count}: {message}"
            )
        if result.failure is not None:
            lines.append(
                f"{_terminal_safe(result.path)}: failed ({result.failure.code}): "
                f"{_terminal_safe(result.failure.message)}"
            )
    for error in report.run_errors:
        location = f" {error.path}" if error.path else ""
        lines.append(
            f"rtcheck: {error.code}{_terminal_safe(location)}: "
            f"{_terminal_safe(error.message)}"
        )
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
                    "model_basis": diagnostic.model_basis,
                    "evidence": diagnostic.evidence,
                    "evidence_limits": list(diagnostic.evidence_limits),
                    "producer": diagnostic.producer,
                    "consumer": diagnostic.consumer,
                    "line": diagnostic.line,
                    "column": diagnostic.column,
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
                        "reason": event.reason,
                        "occurrences": event.occurrences,
                    }
                    for event in result.coverage_events
                ],
                "model_coverage": [
                    {
                        **asdict(item),
                        "parsed_options": [
                            asdict(option) for option in item.parsed_options
                        ],
                    }
                    for item in result.model_coverage
                ],
                "model_coverage_omitted": result.model_coverage_omitted,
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
        "schema_version": 1,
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
        "schema_version": 1,
        "files": [],
        "run_errors": [
            {"code": "config_error", "message": message, "path": None}
        ],
        "exit_code": exit_code,
    }
    return json.dumps(output, ensure_ascii=False, separators=(",", ":")) + "\n"


def render_github(
    report: ScanReport,
    config: EffectiveConfig,
    exit_code: int,
) -> str:
    """Render GitHub workflow annotations and retain overflow in plain logs."""
    summary = _summary(report)
    lines = [
        f"RTCheck scanned {summary['selected']} file(s); "
        f"{summary['pipelines_checked']} pipeline(s) fully checked.",
        "Command models: "
        f"{summary['model_coverage']['models_present']} present; "
        f"{summary['model_coverage']['invocations_supported']} invocation shape(s) verified.",
    ]
    annotations: list[tuple[str, str]] = []
    for result in report.files:
        for diagnostic, rule_id, severity in visible_diagnostics(
            result.diagnostics, config
        ):
            message = diagnostic.message
            if diagnostic.witness is not None:
                message += f" (counterexample: {diagnostic.witness})"
            title = f"RTCheck {rule_id}" if rule_id else "RTCheck"
            annotations.append(
                (
                    _github_annotation(
                        severity,
                        title,
                        message,
                        result.path,
                        diagnostic.line,
                        diagnostic.column,
                    ),
                    f"{severity}: {_terminal_safe(result.path)}: "
                    f"{_terminal_safe(message)}",
                )
            )
        for event in result.coverage_events:
            message = event.message or event.kind
            annotations.append(
                (
                    _github_annotation(
                        "warning",
                        f"RTCheck coverage {event.kind}",
                        message,
                        result.path,
                        event.line,
                        None,
                    ),
                    f"warning: {_terminal_safe(result.path)}: "
                    f"{event.kind}: {_terminal_safe(message)}",
                )
            )
        if result.failure is not None:
            annotations.append(
                (
                    _github_annotation(
                        "error",
                        f"RTCheck {result.failure.code}",
                        result.failure.message,
                        result.path,
                        None,
                        None,
                    ),
                    f"error: {_terminal_safe(result.path)}: "
                    f"{result.failure.code}: "
                    f"{_terminal_safe(result.failure.message)}",
                )
            )
    for error in report.run_errors:
        annotations.append(
            (
                _github_annotation(
                    "error",
                    f"RTCheck {error.code}",
                    error.message,
                    error.path,
                    None,
                    None,
                ),
                f"error: {error.code}: {_terminal_safe(error.message)}",
            )
        )

    for annotation, _ in annotations[:MAX_GITHUB_ANNOTATIONS]:
        lines.append(annotation)
    overflow = annotations[MAX_GITHUB_ANNOTATIONS:]
    if overflow:
        lines.append(
            f"RTCheck emitted {MAX_GITHUB_ANNOTATIONS} annotations; "
            f"{len(overflow)} additional result(s) are listed below."
        )
        lines.extend(log_line for _, log_line in overflow)
    lines.append(f"RTCheck exit code: {exit_code}")
    return "\n".join(lines) + "\n"


def _terminal_safe(value: str) -> str:
    escaped: list[str] = []
    for character in value:
        if character.isprintable():
            escaped.append(character)
        elif character == "\n":
            escaped.append("\\n")
        elif character == "\r":
            escaped.append("\\r")
        elif character == "\t":
            escaped.append("\\t")
        elif ord(character) <= 0xFF:
            escaped.append(f"\\x{ord(character):02x}")
        elif ord(character) <= 0xFFFF:
            escaped.append(f"\\u{ord(character):04x}")
        else:
            escaped.append(f"\\U{ord(character):08x}")
    return "".join(escaped)


def _github_annotation(
    level: str,
    title: str,
    message: str,
    path: str | None,
    line: int | None,
    column: int | None,
) -> str:
    properties: list[str] = []
    if path is not None:
        properties.append(f"file={_github_property(path)}")
    if line is not None:
        properties.append(f"line={line}")
    if column is not None:
        properties.append(f"col={column}")
    properties.append(f"title={_github_property(title)}")
    return (
        f"::{level} {','.join(properties)}::"
        f"{_github_message(message)}"
    )


def _github_property(value: str) -> str:
    return _github_escape(value, property_value=True)


def _github_message(value: str) -> str:
    return _github_escape(value, property_value=False)


def _github_escape(value: str, *, property_value: bool) -> str:
    escaped: list[str] = []
    for character in value:
        if character == "%":
            escaped.append("%25")
        elif character == "\r":
            escaped.append("%0D")
        elif character == "\n":
            escaped.append("%0A")
        elif property_value and character == ":":
            escaped.append("%3A")
        elif property_value and character == ",":
            escaped.append("%2C")
        elif character.isprintable():
            escaped.append(character)
        else:
            escaped.append(_terminal_safe(character))
    return "".join(escaped)


def _summary(report: ScanReport) -> dict[str, object]:
    counts = Counter(result.status.value for result in report.files)
    model_coverage_counts = Counter()
    for result in report.files:
        model_coverage_counts["records"] += len(result.model_coverage)
        model_coverage_counts["omitted"] += result.model_coverage_omitted
        for item in result.model_coverage:
            model_coverage_counts["models_present"] += item.model_present
            model_coverage_counts["invocations_supported"] += (
                item.invocation_supported
            )
            model_coverage_counts[item.precision] += 1
            model_coverage_counts["generic_fallbacks"] += (
                item.model_source == "generic_fallback"
                or item.resolution == "generic_fallback"
            )
    coverage_events: Counter[str] = Counter()
    for result in report.files:
        for event in result.coverage_events:
            coverage_events[event.kind] += event.occurrences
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
        "coverage_event_counts": dict(sorted(coverage_events.items())),
        "model_coverage": {
            "records": model_coverage_counts["records"],
            "omitted": model_coverage_counts["omitted"],
            "models_present": model_coverage_counts["models_present"],
            "invocations_supported": model_coverage_counts[
                "invocations_supported"
            ],
            "exact": model_coverage_counts["exact"],
            "approximate": model_coverage_counts["approximate"],
            "unverified": model_coverage_counts["unverified"],
            "generic_fallbacks": model_coverage_counts["generic_fallbacks"],
        },
    }
