#!/usr/bin/env python3
"""Run the pinned RTCheck container and publish its JSON report to Actions."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


IMAGE = (
    "ghcr.io/plusonece/rtcheck@sha256:"
    "5d0b9a8e0de191b22605a145596dfea7c572df7f78ca6c125bed09369dfaae60"
)
VALID_FAIL_ON = {"none", "error", "warning"}
MAX_ANNOTATIONS = 50


def main() -> int:
    workspace_text = required_env("GITHUB_WORKSPACE")
    workspace = Path(workspace_text).resolve(strict=True)
    if not workspace.is_dir():
        return fail("GITHUB_WORKSPACE is not a directory", 2)

    head = git_head(workspace)
    if head is None:
        return fail("GITHUB_WORKSPACE is not a Git worktree", 2)

    try:
        paths = validated_paths(workspace, os.environ.get("RTCHECK_PATHS", "."))
        command = docker_command(workspace, paths)
    except ValueError as error:
        return fail(str(error), 2)

    runner_temp = Path(required_env("RUNNER_TEMP"))
    runner_temp.mkdir(parents=True, exist_ok=True)
    report_file = tempfile.NamedTemporaryFile(
        mode="w+b",
        prefix="rtcheck-report-",
        suffix=".json",
        dir=runner_temp,
        delete=False,
    )
    report_path = Path(report_file.name)
    try:
        result = subprocess.run(command, stdout=report_file, check=False)
    except OSError as error:
        report_file.close()
        write_output({"report-path": str(report_path), "exit-code": "2"})
        return fail(f"cannot run Docker: {error}", 2)
    finally:
        if not report_file.closed:
            report_file.close()

    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        write_output(
            {
                "report-path": str(report_path),
                "exit-code": str(result.returncode),
                "head": head,
            }
        )
        return fail(
            "the pinned RTCheck container did not produce a valid JSON report; "
            f"Docker exit code: {result.returncode}",
            result.returncode or 2,
        )

    cli_exit_code = report.get("exit_code")
    if not isinstance(cli_exit_code, int) or cli_exit_code != result.returncode:
        write_output(
            {
                "report-path": str(report_path),
                "exit-code": str(result.returncode),
                "head": head,
            }
        )
        return fail(
            "container exit code did not match the JSON report",
            result.returncode or 2,
        )

    summary = report.get("summary") or {}
    tool = report.get("tool") or {}
    outputs = {
        "report-path": str(report_path),
        "exit-code": str(cli_exit_code),
        "selected": str(summary.get("selected", len(report.get("files", [])))),
        "selected-files": json.dumps(
            [item.get("path") for item in report.get("files", [])],
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        "checked": str(summary.get("checked", 0)),
        "pipelines-checked": str(summary.get("pipelines_checked", 0)),
        "config-source": str(report.get("config_source") or "none"),
        "version": str(tool.get("version", "unknown")),
        "head": head,
    }
    write_output(outputs)
    emit_annotations(report)
    write_summary(report, outputs)
    print(
        "RTCheck "
        f"{outputs['version']} checked HEAD {head}: "
        f"{outputs['selected']} file(s), "
        f"{outputs['pipelines-checked']} pipeline(s) fully checked."
    )
    return cli_exit_code


def required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"required environment variable {name} is not set")
    return value


def git_head(workspace: Path) -> str | None:
    try:
        root = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        head = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    if Path(root).resolve() != workspace or not re.fullmatch(r"[0-9a-f]{40,64}", head):
        return None
    return head


def validated_paths(workspace: Path, raw_paths: str) -> list[str]:
    entries = raw_paths.splitlines()
    if not entries:
        entries = ["."]
    if all(not entry for entry in entries):
        entries = ["."]

    selected: list[str] = []
    for raw_path in entries:
        if raw_path == "":
            continue
        candidate = Path(raw_path)
        if candidate.is_absolute():
            raise ValueError(
                "Action path must be relative to GITHUB_WORKSPACE: "
                f"{raw_path!r}"
            )
        try:
            resolved = (workspace / candidate).resolve(strict=False)
            resolved.relative_to(workspace)
        except (OSError, RuntimeError, ValueError) as error:
            raise ValueError(
                f"Action path resolves outside GITHUB_WORKSPACE: {raw_path!r}"
            ) from error
        selected.append(raw_path)

    if not selected:
        raise ValueError("Action paths did not contain a file or directory")
    return selected


def docker_command(workspace: Path, paths: list[str]) -> list[str]:
    command = [
        "docker",
        "run",
        "--rm",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,nosuid,size=64m",
        "--mount",
        f"type=bind,source={workspace},target=/workspace,readonly",
        "--workdir",
        "/workspace",
        IMAGE,
        "--format",
        "json",
    ]
    fail_on = os.environ.get("RTCHECK_FAIL_ON", "").strip()
    if fail_on:
        if fail_on not in VALID_FAIL_ON:
            raise ValueError("fail-on must be none, error, or warning")
        command.extend(("--fail-on", fail_on))

    command.append("--shell-only")
    fail_on_incomplete = parse_boolean("RTCHECK_FAIL_ON_INCOMPLETE", "")
    if fail_on_incomplete is True:
        command.append("--fail-on-incomplete")
    elif fail_on_incomplete is False:
        command.append("--no-fail-on-incomplete")

    if parse_boolean("RTCHECK_REQUIRE_CHECKED_PIPELINE", "false"):
        command.append("--require-checked-pipeline")

    command.append("--")
    command.extend(paths)
    return command


def parse_boolean(name: str, default: str) -> bool | None:
    value = os.environ.get(name, default).strip().lower()
    if not value:
        return None
    if value in {"true", "1", "yes"}:
        return True
    if value in {"false", "0", "no"}:
        return False
    raise ValueError(f"{name} must be true or false")


def emit_annotations(report: dict[str, Any]) -> None:
    annotations: list[str] = []
    for file_result in report.get("files", []):
        path = file_result.get("path")
        for diagnostic in file_result.get("diagnostics", []):
            severity = diagnostic.get("severity")
            if severity not in {"error", "warning", "notice"}:
                continue
            rule_id = diagnostic.get("rule_id")
            title = f"RTCheck {rule_id}" if rule_id else "RTCheck"
            message = str(diagnostic.get("message", ""))
            witness = diagnostic.get("witness")
            if witness is not None:
                message += f" (counterexample: {witness})"
            annotations.append(
                annotation(
                    severity,
                    title,
                    message,
                    path,
                    diagnostic.get("line"),
                    diagnostic.get("column"),
                )
            )
        for event in file_result.get("coverage_events", []):
            annotations.append(
                annotation(
                    "warning",
                    f"RTCheck coverage {event.get('kind', 'unknown')}",
                    str(event.get("message") or event.get("kind", "coverage gap")),
                    path,
                    event.get("line"),
                    None,
                )
            )
        failure = file_result.get("failure")
        if failure:
            annotations.append(
                annotation(
                    "error",
                    f"RTCheck {failure.get('code', 'analysis failure')}",
                    str(failure.get("message", "analysis failed")),
                    path,
                    None,
                    None,
                )
            )

    for error in report.get("run_errors", []):
        annotations.append(
            annotation(
                "error",
                f"RTCheck {error.get('code', 'scan error')}",
                str(error.get("message", "scan failed")),
                error.get("path"),
                None,
                None,
            )
        )

    for item in annotations[:MAX_ANNOTATIONS]:
        print(item)
    if len(annotations) > MAX_ANNOTATIONS:
        print(
            "RTCheck emitted the first "
            f"{MAX_ANNOTATIONS} of {len(annotations)} annotations; "
            "the complete report is available at the report-path output."
        )


def annotation(
    level: str,
    title: str,
    message: str,
    path: object,
    line: object,
    column: object,
) -> str:
    properties = [f"title={escape_property(title)}"]
    if path is not None:
        properties.insert(0, f"file={escape_property(str(path))}")
    if isinstance(line, int) and line > 0:
        properties.append(f"line={line}")
    if isinstance(column, int) and column > 0:
        properties.append(f"col={column}")
    return f"::{level} {','.join(properties)}::{escape_data(message)}"


def escape_data(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(value: str) -> str:
    return (
        escape_data(value)
        .replace(":", "%3A")
        .replace(",", "%2C")
    )


def write_output(values: dict[str, str]) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        raise RuntimeError("GITHUB_OUTPUT is not set")
    with Path(output_path).open("a", encoding="utf-8") as output:
        for name, value in values.items():
            output.write(f"{name}={value}\n")


def write_summary(report: dict[str, Any], outputs: dict[str, str]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    counts = report.get("summary") or {}
    body = "\n".join(
        [
            "## RTCheck",
            "",
            f"- Commit: `{outputs['head']}`",
            f"- Version: `{outputs['version']}`",
            f"- Configuration: `{outputs['config-source']}`",
            f"- Files: {counts.get('selected', 0)} selected, "
            f"{counts.get('checked', 0)} checked, "
            f"{counts.get('partial', 0)} partial, "
            f"{counts.get('failed', 0)} failed",
            f"- Pipelines: {counts.get('pipelines_found', 0)} found, "
            f"{counts.get('pipelines_checked', 0)} fully checked",
            f"- JSON report: `{outputs['report-path']}`",
            "",
        ]
    )
    with Path(summary_path).open("a", encoding="utf-8") as summary:
        summary.write(body)


def fail(message: str, exit_code: int) -> int:
    print(f"RTCheck Action: {message}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError) as error:
        print(f"RTCheck Action: {error}", file=sys.stderr)
        raise SystemExit(2)
