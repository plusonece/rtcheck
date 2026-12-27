"""Adapt the pinned RT parser and checker to RTCheck file results."""

from __future__ import annotations

import tempfile
from collections.abc import Sequence
from pathlib import Path

from rtcheck.result import (
    CoverageEvent,
    EngineDiagnostic,
    FileFailure,
    FileStatus,
    ScanPlan,
    ScanReport,
    ScanResult,
)
from rtcheck.rt_isolation import install_default_guards
from rtcheck.limits import MAX_SOURCE_BYTES


class RTAdapter:
    """Own the RT process state and analyze one immutable script snapshot."""

    def __init__(self, temporary_directory: Path | None = None) -> None:
        self._temporary_directory = temporary_directory
        self._blocked_concretizations: list[tuple[str, Path]] = []
        install_default_guards(self._record_blocked_concretization)
        self._install_raw_witness_patch()

    def analyze_plan(self, plan: ScanPlan) -> ScanReport:
        results = tuple(
            self.analyze_file(path, plan.workspace)
            for path in plan.paths
        )
        return ScanReport(
            files=results,
            excluded_count=plan.excluded_count,
            run_errors=plan.run_errors,
        )

    def analyze_file(self, path: Path, workspace: Path) -> ScanResult:
        display_path = self._display_path(path, workspace)
        try:
            source_path = path.resolve(strict=True)
            if not source_path.is_file():
                raise OSError("input is not a regular file")
            if source_path.stat().st_size > MAX_SOURCE_BYTES:
                return self._failed(
                    display_path,
                    "resource_limit",
                    f"source exceeds the {MAX_SOURCE_BYTES}-byte limit",
                )
            with source_path.open("rb") as source_file:
                source_bytes = source_file.read(MAX_SOURCE_BYTES + 1)
        except (OSError, RuntimeError) as error:
            return self._failed(display_path, "read_error", str(error))
        if len(source_bytes) > MAX_SOURCE_BYTES:
            return self._failed(
                display_path,
                "resource_limit",
                f"source exceeds the {MAX_SOURCE_BYTES}-byte limit",
            )

        try:
            source_text = source_bytes.decode("utf-8")
        except UnicodeDecodeError as error:
            return self._failed(display_path, "decode_error", str(error))

        self._blocked_concretizations.clear()
        try:
            with tempfile.TemporaryDirectory(
                prefix="rtcheck-source-",
                dir=self._temporary_directory,
            ) as temporary_directory:
                snapshot_path = Path(temporary_directory) / "script.sh"
                snapshot_path.write_text(source_text, encoding="utf-8")
                pipelines = self._parse_snapshot(snapshot_path)
        except Exception as error:
            return self._failed(display_path, "parse_error", str(error))

        pipeline_count = len(pipelines)
        checked_count = 0
        diagnostics: list[EngineDiagnostic] = []
        coverage_events = self._concretization_events(source_text)
        first_failure: FileFailure | None = None

        for pipeline in pipelines:
            pipeline_diagnostics, pipeline_events, checked, failure = (
                self._check_pipeline(pipeline)
            )
            diagnostics.extend(pipeline_diagnostics)
            coverage_events.extend(pipeline_events)
            checked_count += int(checked)
            if first_failure is None and failure is not None:
                first_failure = failure

        if first_failure is not None:
            status = FileStatus.FAILED
        elif coverage_events:
            status = FileStatus.PARTIAL
        elif pipeline_count == 0:
            status = FileStatus.NO_PIPELINE
        else:
            status = FileStatus.CHECKED

        return ScanResult(
            path=display_path,
            status=status,
            pipelines_found=pipeline_count,
            pipelines_checked=checked_count,
            diagnostics=tuple(diagnostics),
            coverage_events=tuple(coverage_events),
            failure=first_failure,
        )

    def _parse_snapshot(self, path: Path) -> list[object]:
        from rt.shell.parser import parse_pipelines

        return list(parse_pipelines(path))

    def _check_pipeline(
        self,
        pipeline: object,
    ) -> tuple[
        list[EngineDiagnostic],
        list[CoverageEvent],
        bool,
        FileFailure | None,
    ]:
        from shasta import ast_node as ast
        from rt.type_checking.annotations import EnvAnnotationKind
        from rt.type_checking.checker import (
            AssertionViolationError,
            ContainsViolationError,
            HeuristicViolationError,
            InputMismatchError,
            type_check,
        )

        command_nodes = [
            item for item in pipeline.ast.items if isinstance(item, ast.CommandNode)
        ]
        events: list[CoverageEvent] = []

        non_command_items = [
            item for item in pipeline.ast.items if not isinstance(item, ast.CommandNode)
        ]
        if non_command_items:
            names = sorted({type(item).__name__ for item in non_command_items})
            line = next(
                (
                    getattr(item, "line_number", None)
                    for item in non_command_items
                    if getattr(item, "line_number", None) is not None
                ),
                None,
            )
            events.append(
                CoverageEvent(
                    kind="unsupported_pipeline",
                    line=line,
                    message=(
                        "RT omitted non-command pipeline stages from its command list: "
                        + ", ".join(names)
                    ),
                )
            )

        if len(command_nodes) != len(pipeline.commands):
            events.append(
                CoverageEvent(
                    kind="unsupported_pipeline",
                    message="RT pipeline AST and command list have different lengths",
                )
            )

        command_names = [
            invocation.cmd_name for invocation, _ in pipeline.commands
        ]
        for index, command_node in enumerate(command_nodes):
            command_name = (
                command_names[index] if index < len(command_names) else "unknown"
            )
            if command_node.redir_list:
                events.append(
                    CoverageEvent(
                        kind="unsupported_pipeline",
                        line=command_node.line_number,
                        command=command_name,
                        message="command redirection changes the analyzed stream",
                    )
                )
            if command_node.assignments:
                events.append(
                    CoverageEvent(
                        kind="unsupported_pipeline",
                        line=command_node.line_number,
                        command=command_name,
                        message="command prefix assignments are not modeled",
                    )
                )

        for index, (invocation, _) in enumerate(pipeline.commands):
            if invocation.cmd_name == "unknown":
                events.append(
                    CoverageEvent(
                        kind="unmodeled_command",
                        line=self._line_for_command(command_nodes, index),
                        command="unknown",
                        message="RT could not parse this command invocation",
                    )
                )

        has_concretization = any(
            annotation.kind == EnvAnnotationKind.CONCRETIZE
            for annotations in pipeline.env.values()
            for annotation in annotations
        )
        if events:
            return [], events, False, None

        try:
            errors = list(type_check(pipeline, heuristics=()))
            diagnostics = [
                self._map_diagnostic(error, command_nodes, command_names)
                for error in errors
                if isinstance(
                    error,
                    (
                        InputMismatchError,
                        AssertionViolationError,
                        ContainsViolationError,
                        HeuristicViolationError,
                    ),
                )
            ]
        except Exception as error:
            return (
                [],
                [],
                False,
                FileFailure(code="engine_error", message=str(error)),
            )

        return diagnostics, [], not has_concretization, None

    def _map_diagnostic(
        self,
        error: object,
        command_nodes: Sequence[object],
        command_names: Sequence[str],
    ) -> EngineDiagnostic:
        from rt.type_checking.checker import (
            AssertionViolationError,
            ContainsViolationError,
            HeuristicViolationError,
            InputMismatchError,
        )

        command_index = error.cmd_idx
        command_node = command_nodes[command_index]
        invocation_name = command_names[command_index]

        if isinstance(error, InputMismatchError):
            return EngineDiagnostic(
                kind="input_mismatch",
                command_index=command_index,
                command=invocation_name,
                line=command_node.line_number,
                message=f"{invocation_name} input does not satisfy its RT model",
                witness=error.witness,
                actual_type=self._regex(error.actual),
                expected_type=self._regex(error.expected),
            )
        if isinstance(error, AssertionViolationError):
            return EngineDiagnostic(
                kind="assertion_violation",
                command_index=command_index,
                command=invocation_name,
                line=command_node.line_number,
                message=f"{invocation_name} output violates an RT assertion",
                witness=error.witness,
                actual_type=self._regex(error.output),
                expected_type=error.asserted,
            )
        if isinstance(error, ContainsViolationError):
            return EngineDiagnostic(
                kind="contains_violation",
                command_index=command_index,
                command=invocation_name,
                line=command_node.line_number,
                message=f"{invocation_name} stream violates a contains assertion",
                witness=error.witness,
                actual_type=self._regex(error.stream),
                expected_type=error.pattern,
            )
        if isinstance(error, HeuristicViolationError):
            return EngineDiagnostic(
                kind="heuristic_violation",
                command_index=command_index,
                command=invocation_name,
                line=command_node.line_number,
                message=error.message,
            )
        raise TypeError(f"unsupported RT diagnostic: {type(error).__name__}")

    def _record_blocked_concretization(self, path: str, script: Path) -> None:
        self._blocked_concretizations.append((path, script))

    def _concretization_events(self, source_text: str) -> list[CoverageEvent]:
        events: list[CoverageEvent] = []
        for concretized_path, _ in self._blocked_concretizations:
            line = self._concretization_line(source_text, concretized_path)
            events.append(
                CoverageEvent(
                    kind="concretization_unavailable",
                    line=line,
                    message="default analysis did not read a concretized file",
                )
            )
        return events

    @staticmethod
    def _install_raw_witness_patch() -> None:
        from rt.constants import NO_NEWLINE_AUTOMATON
        from rt.regex import PosixClass
        from rt.regular_types.stream_type import StreamType

        if getattr(StreamType.is_subtype, "_rtcheck_raw_witness", False):
            return

        def is_subtype(
            actual: StreamType,
            expected: StreamType,
            with_witness: bool = False,
        ) -> bool | tuple[bool, str | None]:
            is_subtype_result = actual.automaton.subsetOf(expected.automaton)
            if not with_witness:
                return is_subtype_result
            if is_subtype_result:
                return True, None

            difference = actual.automaton.minus(expected.automaton)
            printable_difference = difference.intersection(
                PosixClass.PRINT.to_automaton()
            )
            single_line_difference = printable_difference.intersection(
                NO_NEWLINE_AUTOMATON
            )
            if not single_line_difference.isEmpty():
                witness = single_line_difference.getShortestExample(True)
            elif not printable_difference.isEmpty():
                witness = printable_difference.getShortestExample(True)
            else:
                witness = difference.getShortestExample(True)
            return False, str(witness)

        setattr(is_subtype, "_rtcheck_raw_witness", True)
        StreamType.is_subtype = is_subtype

    @staticmethod
    def _display_path(path: Path, workspace: Path) -> str:
        resolved_path = path.resolve()
        resolved_workspace = workspace.resolve()
        try:
            return resolved_path.relative_to(resolved_workspace).as_posix()
        except ValueError:
            return resolved_path.as_posix()

    @staticmethod
    def _failed(path: str, code: str, message: str) -> ScanResult:
        return ScanResult(
            path=path,
            status=FileStatus.FAILED,
            pipelines_found=None,
            pipelines_checked=None,
            failure=FileFailure(code=code, message=message),
        )

    @staticmethod
    def _line_for_command(command_nodes: Sequence[object], index: int) -> int | None:
        if 0 <= index < len(command_nodes):
            return command_nodes[index].line_number
        return None

    @staticmethod
    def _concretization_line(source_text: str, path: str | None = None) -> int | None:
        for line_number, line in enumerate(source_text.splitlines(), start=1):
            if "@concretize" in line and (path is None or path in line):
                return line_number
        return None

    @staticmethod
    def _regex(stream_type: object) -> str | None:
        return stream_type.regex
