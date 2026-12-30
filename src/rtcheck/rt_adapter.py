"""Adapt the pinned RT parser and checker to RTCheck file results."""

from __future__ import annotations

import hashlib
import re
import tempfile
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import replace
from importlib.resources import files
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
from typing import Iterator

from rtcheck.result import (
    CommandModelCoverage,
    CoverageEvent,
    EngineDiagnostic,
    FileFailure,
    FileStatus,
    ParsedOptionShape,
    ScanPlan,
    ScanReport,
    ScanResult,
)
from rtcheck.limits import (
    MAX_CONCRETIZED_FILE_BYTES,
    MAX_MODEL_COVERAGE_RECORDS_PER_FILE,
    MAX_SOURCE_BYTES,
)
from rtcheck.model_support import (
    COMMAND_MODEL_SUPPORT,
    match_invocation,
    option_shapes,
    operand_shape,
)
from rtcheck.rt_isolation import (
    allow_bounded_concretization,
    concretize_bounded_snapshot,
    install_default_guards,
)


_MODEL_RESOLUTION_LOCK = RLock()
_AGGREGATED_MODEL_EVENT_KINDS = {
    "unmodeled_command",
    "model_resolution_fallback",
    "model_approximation",
    "assumed_context",
}


def _independent_heuristics() -> tuple[type, ...]:
    """Return RT hints that cannot modify type propagation or skip assertions."""
    from rt.type_checking.heuristics import (
        Context,
        NoIgnoredInput,
        NoUselessComposition,
    )
    from rt.regular_types.stream_transform import Input, StreamTransform

    class ReviewedNoIgnoredInput(NoIgnoredInput):
        @staticmethod
        def is_violated(ctx: Context) -> bool:
            return (
                ctx.inv.cmd_name == "echo"
                and NoIgnoredInput.is_violated(ctx)
            )

    def depends_on_stdin(transform: StreamTransform) -> bool:
        if isinstance(transform, Input):
            return True
        return any(
            depends_on_stdin(value)
            for value in vars(transform).values()
            if isinstance(value, StreamTransform)
        )

    class ReviewedNoUselessComposition(NoUselessComposition):
        @staticmethod
        def is_violated(ctx: Context) -> bool:
            return depends_on_stdin(ctx.typ.transform) and (
                NoUselessComposition.is_violated(ctx)
            )

    return (ReviewedNoIgnoredInput, ReviewedNoUselessComposition)


class RTAdapter:
    """Own the RT process state and analyze one immutable script snapshot."""

    def __init__(self, temporary_directory: Path | None = None) -> None:
        self._temporary_directory = temporary_directory
        self._blocked_concretizations: list[tuple[str, Path, str]] = []
        self._used_concretizations: list[tuple[str, str]] = []
        self._used_concretization_contexts: set[tuple[int, str]] = set()
        self._model_source_hashes: dict[tuple[str, str], str] = {}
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

    def analyze_file(
        self,
        path: Path,
        workspace: Path,
        concretize: bool = False,
    ) -> ScanResult:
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
        self._used_concretizations.clear()
        self._used_concretization_contexts.clear()
        try:
            with tempfile.TemporaryDirectory(
                prefix="rtcheck-source-",
                dir=self._temporary_directory,
            ) as temporary_directory:
                snapshot_path = Path(temporary_directory) / "script.sh"
                snapshot_path.write_text(source_text, encoding="utf-8")
                pipelines = self._parse_snapshot(
                    snapshot_path,
                    source_path=source_path,
                    workspace=workspace,
                    temporary_directory=Path(temporary_directory),
                    concretize=concretize,
                    source_text=source_text,
                )
        except Exception as error:
            failed = self._failed(display_path, "parse_error", str(error))
            concrete_events = self._concretization_events(source_text)
            concrete_events.extend(self._used_concretization_events(source_text))
            return replace(
                failed,
                coverage_events=tuple(concrete_events),
                environment_dependent=bool(self._used_concretizations),
            )

        pipeline_count = len(pipelines)
        checked_count = 0
        diagnostics: list[EngineDiagnostic] = []
        coverage_events = self._concretization_events(source_text)
        coverage_events.extend(
            self._used_concretization_events(source_text)
        )
        model_coverage: list[CommandModelCoverage] = []
        model_coverage_omitted = 0
        model_event_positions: dict[
            tuple[str, str | None, str | None, str | None], int
        ] = {}
        first_failure: FileFailure | None = None

        def add_pipeline_event(event: CoverageEvent) -> None:
            if event.kind not in _AGGREGATED_MODEL_EVENT_KINDS:
                coverage_events.append(event)
                return
            key = (event.kind, event.command, event.reason, event.message)
            position = model_event_positions.get(key)
            if position is None:
                model_event_positions[key] = len(coverage_events)
                coverage_events.append(event)
                return
            coverage_events[position] = replace(
                coverage_events[position],
                occurrences=coverage_events[position].occurrences + event.occurrences,
            )

        for pipeline in pipelines:
            (
                pipeline_diagnostics,
                pipeline_events,
                pipeline_models,
                checked,
                failure,
            ) = (
                self._check_pipeline(pipeline, source_text)
            )
            diagnostics.extend(pipeline_diagnostics)
            for event in pipeline_events:
                add_pipeline_event(event)
            available = MAX_MODEL_COVERAGE_RECORDS_PER_FILE - len(model_coverage)
            if available > 0:
                model_coverage.extend(pipeline_models[:available])
            model_coverage_omitted += max(0, len(pipeline_models) - available)
            checked_count += int(checked)
            if first_failure is None and failure is not None:
                first_failure = failure

        if model_coverage_omitted:
            coverage_events.append(
                CoverageEvent(
                    kind="model_coverage_truncated",
                    message=(
                        "per-command model coverage exceeded the "
                        f"{MAX_MODEL_COVERAGE_RECORDS_PER_FILE}-record limit"
                    ),
                    reason="record_limit",
                    occurrences=model_coverage_omitted,
                )
            )

        if first_failure is not None:
            status = FileStatus.FAILED
        elif any(event.kind != "model_approximation" for event in coverage_events):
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
            model_coverage=tuple(model_coverage),
            model_coverage_omitted=model_coverage_omitted,
            failure=first_failure,
            environment_dependent=bool(self._used_concretizations),
        )

    def _parse_snapshot(
        self,
        path: Path,
        source_path: Path | None = None,
        workspace: Path | None = None,
        temporary_directory: Path | None = None,
        concretize: bool = False,
        source_text: str | None = None,
    ) -> list[object]:
        from rt.shell.parser import parse_pipelines

        if not concretize:
            return list(parse_pipelines(path))
        if source_path is None or workspace is None or temporary_directory is None:
            raise ValueError("bounded concretization needs source and workspace paths")
        if source_text is None:
            raise ValueError("bounded concretization needs the source snapshot text")

        blocked_pipelines = list(parse_pipelines(path))
        allowed_paths = self._concretization_requests(
            blocked_pipelines,
            source_text,
        )
        self._blocked_concretizations.clear()
        pattern_cache: dict[str, str] = {}

        def bounded_concretize(path_value: str, script: Path) -> str:
            return self._bounded_concretize_file(
                path_value,
                source_path,
                workspace,
                temporary_directory,
                allowed_paths,
                pattern_cache,
            )

        with allow_bounded_concretization(bounded_concretize):
            pipelines = list(parse_pipelines(path))
        self._normalize_concretization_annotations(pipelines)
        return pipelines

    @staticmethod
    def _normalize_concretization_annotations(
        pipelines: Sequence[object],
    ) -> None:
        from rt.type_checking.annotations import EnvAnnotationKind

        for pipeline in pipelines:
            env_annotations = pipeline.env
            if not isinstance(env_annotations, dict):
                continue
            additions: dict[str, list[object]] = {}
            for name, annotations in list(env_annotations.items()):
                concrete_annotations = [
                    annotation
                    for annotation in annotations
                    if annotation.kind == EnvAnnotationKind.CONCRETIZE
                ]
                if not concrete_annotations:
                    continue
                aliases = {f"${name}", f"${{{name}}}"}
                for invocation, _ in pipeline.commands:
                    for operand in invocation.operand_list:
                        if operand.name not in aliases:
                            continue
                        existing = env_annotations.get(operand.name, ())
                        additions.setdefault(operand.name, []).extend(
                            annotation
                            for annotation in concrete_annotations
                            if annotation not in existing
                            and annotation not in additions.get(operand.name, ())
                        )
            for alias, annotations in additions.items():
                env_annotations.setdefault(alias, []).extend(annotations)

    def _concretization_requests(
        self,
        pipelines: Sequence[object],
        source_text: str,
    ) -> dict[str, set[tuple[int, str]]]:
        from rt.type_checking.annotations import EnvAnnotationKind

        requests: dict[str, set[tuple[int, str]]] = {}
        for pipeline in pipelines:
            command_nodes = [
                item
                for item in pipeline.ast.items
                if type(item).__name__ == "CommandNode"
            ]
            start_line = (
                command_nodes[0].line_number if command_nodes else 1
            )
            for name, annotations in pipeline.env.items():
                if not any(
                    annotation.kind == EnvAnnotationKind.CONCRETIZE
                    for annotation in annotations
                ):
                    continue
                referenced = any(
                    self._command_uses_environment_annotation(
                        invocation,
                        name,
                        EnvAnnotationKind.CONCRETIZE,
                    )
                    for invocation, _ in pipeline.commands
                )
                if not referenced:
                    continue
                path_value = self._concretization_target_for_name(
                    source_text,
                    start_line,
                    name,
                )
                if path_value is not None:
                    requests.setdefault(path_value, set()).add((start_line, name))
        return requests

    @staticmethod
    def _concretization_target_for_name(
        source_text: str,
        pipeline_start_line: int,
        name: str,
    ) -> str | None:
        from rt.shell import parser as shell_parser

        lines = source_text.splitlines()
        start = min(pipeline_start_line - 2, len(lines) - 1)
        for index in range(start, -1, -1):
            line = lines[index]
            if line.strip() and not line.lstrip().startswith("#"):
                break
            match = shell_parser._COLON_PATTERN.match(line)
            if match is None:
                continue
            left = match.group(2) or match.group(3) or match.group(4)
            right = match.group(5) or match.group(6) or match.group(7)
            if match.group(1) == "concretize" and left == name:
                return right
        return None

    def _bounded_concretize_file(
        self,
        path_value: str,
        source_path: Path,
        workspace: Path,
        temporary_directory: Path,
        allowed_paths: dict[str, set[tuple[int, str]]],
        pattern_cache: dict[str, str],
    ) -> str:
        allowed_contexts = allowed_paths.get(path_value)
        if not allowed_contexts:
            self._record_blocked_concretization(
                path_value,
                source_path,
                "unreferenced",
            )
            return ".*"
        if path_value in pattern_cache:
            self._used_concretization_contexts.update(allowed_contexts)
            return pattern_cache[path_value]

        candidate = Path(path_value)
        if not candidate.is_absolute():
            candidate = source_path.parent / candidate
        try:
            resolved_path = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            self._record_blocked_concretization(
                path_value,
                source_path,
                "file_unavailable",
            )
            return ".*"

        workspace_root = workspace.resolve()
        try:
            relative_path = resolved_path.relative_to(workspace_root).as_posix()
        except ValueError:
            self._record_blocked_concretization(
                path_value,
                source_path,
                "path_outside_workspace",
            )
            return ".*"
        if not resolved_path.is_file():
            self._record_blocked_concretization(
                path_value,
                source_path,
                "not_regular_file",
            )
            return ".*"

        try:
            if resolved_path.stat().st_size > MAX_CONCRETIZED_FILE_BYTES:
                self._record_blocked_concretization(
                    path_value,
                    source_path,
                    "file_too_large",
                )
                return ".*"
            with resolved_path.open("rb") as concrete_file:
                concrete_bytes = concrete_file.read(MAX_CONCRETIZED_FILE_BYTES + 1)
        except OSError:
            self._record_blocked_concretization(
                path_value,
                source_path,
                "file_unavailable",
            )
            return ".*"
        if len(concrete_bytes) > MAX_CONCRETIZED_FILE_BYTES:
            self._record_blocked_concretization(
                path_value,
                source_path,
                "file_too_large",
            )
            return ".*"

        snapshot_path = temporary_directory / f"concretized-{len(pattern_cache)}.txt"
        try:
            snapshot_path.write_text(
                concrete_bytes.decode("utf-8", errors="replace"),
                encoding="utf-8",
            )
            pattern = concretize_bounded_snapshot(snapshot_path, source_path)
        except OSError:
            self._record_blocked_concretization(
                path_value,
                source_path,
                "file_unavailable",
            )
            return ".*"
        pattern_cache[path_value] = pattern
        self._used_concretization_contexts.update(allowed_contexts)
        self._used_concretizations.append((path_value, relative_path))
        return pattern

    def _check_pipeline(
        self,
        pipeline: object,
        source_text: str,
    ) -> tuple[
        list[EngineDiagnostic],
        list[CoverageEvent],
        list[CommandModelCoverage],
        bool,
        FileFailure | None,
    ]:
        from shasta import ast_node as ast
        from rt.type_checking.annotations import (
            CommandAnnotationKind,
            EnvAnnotationKind,
        )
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

        try:
            model_records, model_resource_error = self._command_model_records(
                pipeline.commands,
                command_nodes,
            )
        except Exception as error:
            return (
                [],
                events,
                [],
                False,
                FileFailure(
                    code="model_registry_error",
                    message=(
                        "RT command model registry failed "
                        f"({type(error).__name__})"
                    ),
                ),
            )

        pipeline_start_line = (
            command_nodes[0].line_number if command_nodes else 1
        )
        assumption_contexts, assumption_events = self._source_assumption_contexts(
            pipeline.commands,
            pipeline.env,
            source_text,
            pipeline_start_line,
            command_nodes,
        )
        events.extend(assumption_events)

        for record in model_records:
            if record.resolution == "model_resource_error":
                model_resource_error = True
                continue
            if not record.model_present:
                events.append(
                    CoverageEvent(
                        kind="unmodeled_command",
                        line=record.line,
                        command=record.command,
                        message=(
                            "no bundled command model is available; RT would use "
                            "its generic fallback"
                        ),
                        reason="model_missing",
                    )
                )
            elif not record.invocation_supported:
                events.append(
                    CoverageEvent(
                        kind="unmodeled_command",
                        line=record.line,
                        command=record.command,
                        message=(
                            "this parsed invocation shape is outside the reviewed "
                            "command-model support table"
                        ),
                        reason=record.invocation_reason,
                    )
                )

        if model_resource_error:
            return (
                [],
                events,
                model_records,
                False,
                FileFailure(
                    code="model_resource_error",
                    message=(
                        "an expected bundled RT command model could not be loaded"
                    ),
                ),
            )

        if any(event.kind == "unsupported_pipeline" for event in events):
            return [], events, model_records, False, None

        has_concretization = any(
            annotation.kind == EnvAnnotationKind.CONCRETIZE
            for annotations in pipeline.env.values()
            for annotation in annotations
        )

        fallback_exceptions: dict[int, str] = {}
        command_types: list[object] = []
        command_streams: dict[int, tuple[object, object]] = {}
        input_assertion_indices = {
            index
            for index, (_, annotations) in enumerate(pipeline.commands)
            if any(
                annotation.kind == CommandAnnotationKind.ASSERT_INPUT
                for annotation in annotations
            )
        }
        builtin_input_errors: list[object] = []
        try:
            with self._track_command_types(command_types, command_streams):
                with self._track_model_resolver_fallbacks(
                    [invocation for invocation, _ in pipeline.commands],
                    fallback_exceptions,
                ):
                    errors = list(
                        type_check(
                            pipeline,
                            heuristics=_independent_heuristics(),
                        )
                    )
                    if input_assertion_indices:
                        assertion_free_pipeline = SimpleNamespace(
                            commands=[
                                (
                                    invocation,
                                    tuple(
                                        annotation
                                        for annotation in annotations
                                        if annotation.kind
                                        != CommandAnnotationKind.ASSERT_INPUT
                                    ),
                                )
                                for invocation, annotations in pipeline.commands
                            ],
                            env=pipeline.env,
                        )
                        builtin_input_errors = [
                            error
                            for error in type_check(
                                assertion_free_pipeline,
                                heuristics=(),
                            )
                            if isinstance(error, InputMismatchError)
                            and error.cmd_idx in input_assertion_indices
                        ]
        except Exception as error:
            return (
                [],
                events,
                model_records,
                False,
                FileFailure(code="engine_error", message=str(error)),
            )

        resolution_fallback = False
        for index, (invocation, _) in enumerate(pipeline.commands):
            exception_name = fallback_exceptions.get(id(invocation))
            if exception_name is None and model_records[index].model_present:
                model_records[index] = replace(
                    model_records[index], resolution="resolved"
                )
                if model_records[index].precision == "approximate":
                    events.append(
                        CoverageEvent(
                            kind="model_approximation",
                            line=model_records[index].line,
                            command=model_records[index].command,
                            message=(
                                "the verified invocation uses an "
                                "over-approximate model"
                            ),
                            reason="approximate_model",
                        )
                    )
                continue
            if exception_name is None:
                resolution_fallback = True
                model_records[index] = replace(
                    model_records[index],
                    resolution="generic_fallback",
                )
                continue
            resolution_fallback = True
            model_records[index] = replace(
                model_records[index],
                resolution="generic_fallback",
                precision="unverified",
                precision_basis=None,
                fallback_exception=exception_name,
            )
            events.append(
                CoverageEvent(
                    kind="model_resolution_fallback",
                    line=model_records[index].line,
                    command=model_records[index].command,
                    message=(
                        "the bundled resolver raised an exception and RT used its "
                        "generic fallback"
                    ),
                    reason="resolver_exception",
                )
            )

        input_limits, output_limits = self._evidence_limits_by_command(
            pipeline.commands,
            model_records,
            command_types,
            assumption_contexts,
        )
        heuristic_indices: set[int] = set()
        verified_prefix = True
        for index, record in enumerate(model_records):
            verified_prefix = verified_prefix and (
                record.model_present
                and record.invocation_supported
                and record.resolution == "resolved"
            )
            if verified_prefix:
                heuristic_indices.add(index)
        diagnostics: list[EngineDiagnostic] = []
        used_contains_annotations: dict[int, set[int]] = {}
        for error in errors:
            if not isinstance(
                error,
                (
                    InputMismatchError,
                    AssertionViolationError,
                    ContainsViolationError,
                    HeuristicViolationError,
                ),
            ):
                continue
            if (
                isinstance(error, HeuristicViolationError)
                and error.cmd_idx not in heuristic_indices
            ):
                continue
            diagnostic = self._map_diagnostic(error, command_nodes, command_names)
            if isinstance(error, HeuristicViolationError):
                diagnostic = replace(diagnostic, evidence="heuristic")
            if isinstance(error, InputMismatchError):
                annotations = pipeline.commands[error.cmd_idx][1]
                input_assertion = next(
                    (
                        annotation
                        for annotation in reversed(annotations)
                        if annotation.kind == CommandAnnotationKind.ASSERT_INPUT
                    ),
                    None,
                )
                if input_assertion is not None:
                    source_line = self._command_annotation_line(
                        source_text,
                        pipeline_start_line,
                        command_nodes[error.cmd_idx].line_number,
                        input_assertion,
                    )
                    diagnostic = replace(
                        diagnostic,
                        kind="assertion_violation",
                        line=source_line,
                        message=(
                            f"{diagnostic.command} input violates an RT assertion"
                        ),
                    )
                    diagnostic = self._assertion_evidence(
                        diagnostic,
                        error.actual,
                        error.expected,
                        error.witness,
                        input_limits[error.cmd_idx],
                        command_names,
                    )
                else:
                    diagnostic = self._input_mismatch_evidence(
                        diagnostic,
                        error,
                        input_limits[error.cmd_idx],
                        command_names,
                    )
            elif isinstance(error, AssertionViolationError):
                annotations = pipeline.commands[error.cmd_idx][1]
                assertion = next(
                    (
                        annotation
                        for annotation in reversed(annotations)
                        if annotation.kind == CommandAnnotationKind.ASSERT_OUTPUT
                        and annotation.regex == error.asserted
                    ),
                    None,
                )
                diagnostic = self._decorate_format_assertion(
                    diagnostic,
                    error.output,
                    error.cmd_idx,
                    assertion,
                    pipeline,
                    command_streams,
                    output_limits[error.cmd_idx],
                    source_text,
                    pipeline_start_line,
                    command_nodes,
                    command_names,
                )
            elif isinstance(error, ContainsViolationError):
                diagnostic = self._decorate_contains_assertion(
                    diagnostic,
                    error,
                    pipeline,
                    command_streams,
                    input_limits,
                    output_limits,
                    source_text,
                    pipeline_start_line,
                    command_nodes,
                    command_names,
                    used_contains_annotations,
                )
            diagnostic = replace(
                diagnostic,
                column=self._diagnostic_column(
                    source_text,
                    diagnostic.line,
                    self._line_for_command(command_nodes, error.cmd_idx),
                ),
            )
            diagnostics.append(diagnostic)

        for error in builtin_input_errors:
            diagnostic = self._map_diagnostic(error, command_nodes, command_names)
            diagnostics.append(
                self._input_mismatch_evidence(
                    diagnostic,
                    error,
                    input_limits[error.cmd_idx],
                    command_names,
                )
            )

        return (
            diagnostics,
            events,
            model_records,
            not has_concretization
            and not resolution_fallback
            and not any(event.kind != "model_approximation" for event in events),
            None,
        )

    def _source_assumption_contexts(
        self,
        commands: Sequence[tuple[object, object]],
        env_annotations: object,
        source_text: str,
        pipeline_start_line: int,
        command_nodes: Sequence[object],
    ) -> tuple[list[set[str]], list[CoverageEvent]]:
        from rt.type_checking.annotations import (
            CommandAnnotationKind,
            EnvAnnotationKind,
        )

        contexts: list[set[str]] = [set() for _ in commands]
        events: list[CoverageEvent] = []

        for index, (invocation, annotations) in enumerate(commands):
            command = invocation.cmd_name
            if len(command) > 128:
                command = "<long-command>"
            command_line = self._line_for_command(command_nodes, index)
            for annotation in annotations:
                if annotation.kind not in {
                    CommandAnnotationKind.ASSUME_INPUT,
                    CommandAnnotationKind.ASSUME_OUTPUT,
                }:
                    continue
                reason = annotation.kind.value
                contexts[index].add(reason)
                line = self._command_annotation_line(
                    source_text,
                    pipeline_start_line,
                    command_line,
                    annotation,
                )
                events.append(
                    CoverageEvent(
                        kind="assumed_context",
                        line=line,
                        command=command,
                        message="the pipeline depends on a source-level command assumption",
                        reason=reason,
                    )
                )

        for name, annotations in env_annotations.items():
            for annotation in annotations:
                if annotation.kind == EnvAnnotationKind.CONCRETIZE:
                    if (pipeline_start_line, name) not in (
                        self._used_concretization_contexts
                    ):
                        continue
                    reason = "concretized_file"
                elif annotation.kind == EnvAnnotationKind.VAR:
                    reason = "variable_annotation"
                elif annotation.kind == EnvAnnotationKind.FILE:
                    reason = "file_annotation"
                else:
                    continue
                for index, (invocation, _) in enumerate(commands):
                    if not self._command_uses_environment_annotation(
                        invocation,
                        name,
                        annotation.kind,
                    ):
                        continue
                    contexts[index].add(reason)
                    command = invocation.cmd_name
                    if len(command) > 128:
                        command = "<long-command>"
                    line = self._environment_annotation_line(
                        source_text,
                        pipeline_start_line,
                        annotation,
                        command_nodes[index].line_number
                        if index < len(command_nodes)
                        else None,
                    )
                    events.append(
                        CoverageEvent(
                            kind="assumed_context",
                            line=line,
                            command=command,
                            message=(
                                "the pipeline depends on a source-level "
                                "environment annotation"
                            ),
                            reason=reason,
                        )
                    )
        return contexts, events

    @staticmethod
    def _command_uses_environment_annotation(
        invocation: object,
        name: str,
        annotation_kind: object,
    ) -> bool:
        from rt.type_checking.annotations import EnvAnnotationKind

        operands = [operand.name for operand in invocation.operand_list]
        option_arguments: list[str] = []
        for option in invocation.flag_option_list:
            get_arg = getattr(option, "get_arg", None)
            if callable(get_arg):
                argument = get_arg()
                if isinstance(argument, str):
                    option_arguments.append(argument)
        values = operands + option_arguments
        if annotation_kind in {
            EnvAnnotationKind.FILE,
            EnvAnnotationKind.CONCRETIZE,
        }:
            normalized_name = name.strip("{}$")
            variable_pattern = re.compile(
                rf"\$\{{{re.escape(normalized_name)}\}}"
                rf"|\${re.escape(normalized_name)}(?![A-Za-z0-9_])"
            )
            return any(
                value == name or variable_pattern.search(value) is not None
                for value in values
            )

        normalized_name = name.strip("{}$")
        variable_pattern = re.compile(
            rf"\$\{{{re.escape(normalized_name)}\}}"
            rf"|\${re.escape(normalized_name)}(?![A-Za-z0-9_])"
        )
        return any(variable_pattern.search(value) is not None for value in values)

    @staticmethod
    def _command_annotation_line(
        source_text: str,
        pipeline_start_line: int,
        command_line: int | None,
        annotation: object,
    ) -> int | None:
        from rt.shell import parser as shell_parser

        lines = source_text.splitlines()
        start = min(pipeline_start_line - 2, len(lines) - 1)
        for index in range(start, -1, -1):
            line = lines[index]
            if line.strip() and not line.lstrip().startswith("#"):
                break
            match = shell_parser._COLON_PATTERN.match(line)
            if match is not None:
                kind = match.group(1)
                left = match.group(2) or match.group(3) or match.group(4)
                right = match.group(5) or match.group(6) or match.group(7)
                if (
                    kind == annotation.kind.value
                    and left == annotation.command_str
                    and right == annotation.regex
                ):
                    return index + 1
                continue

            match = shell_parser._ARROW_PATTERN.match(line)
            if match is None:
                continue
            kind = match.group(1)
            left = match.group(2) or match.group(3) or match.group(4)
            right = match.group(5) or match.group(6) or match.group(7)
            kind_pair = shell_parser._ARROW_KIND_MAP.get(kind)
            if kind_pair is None:
                continue
            input_kind, output_kind = kind_pair
            if annotation.kind == input_kind:
                matches = (
                    left == annotation.regex and right == annotation.command_str
                )
            elif annotation.kind == output_kind:
                matches = (
                    left == annotation.command_str and right == annotation.regex
                )
            else:
                matches = False
            if matches:
                return index + 1
        return command_line

    @staticmethod
    def _environment_annotation_line(
        source_text: str,
        pipeline_start_line: int,
        annotation: object,
        command_line: int | None,
    ) -> int | None:
        from rt.shell import parser as shell_parser
        from rt.type_checking.annotations import EnvAnnotationKind

        if annotation.kind == EnvAnnotationKind.CONCRETIZE:
            path_value = RTAdapter._concretization_target_for_name(
                source_text,
                pipeline_start_line,
                annotation.name,
            )
            if path_value is not None:
                return RTAdapter._concretization_line(source_text, path_value)
            return command_line

        lines = source_text.splitlines()
        start = min(pipeline_start_line - 2, len(lines) - 1)
        for index in range(start, -1, -1):
            line = lines[index]
            if line.strip() and not line.lstrip().startswith("#"):
                break
            match = shell_parser._COLON_PATTERN.match(line)
            if match is None:
                continue
            left = match.group(2) or match.group(3) or match.group(4)
            right = match.group(5) or match.group(6) or match.group(7)
            if (
                match.group(1) == annotation.kind.value
                and left == annotation.name
                and right == annotation.regex
            ):
                return index + 1
        return command_line

    @staticmethod
    def _evidence_limits_by_command(
        commands: Sequence[tuple[object, object]],
        model_records: Sequence[CommandModelCoverage],
        command_types: Sequence[object],
        assumption_contexts: Sequence[set[str]],
    ) -> tuple[list[tuple[str, ...]], list[tuple[str, ...]]]:
        from rt.regular_types.stream_transform import Constant

        limits = {"unknown_input"}
        input_limits: list[tuple[str, ...]] = []
        output_limits: list[tuple[str, ...]] = []
        for index, record in enumerate(model_records):
            own_limits = RTAdapter._model_evidence_limits(record)
            annotations = commands[index][1]
            assumes_input = any(
                annotation.kind.value == "assume_input"
                for annotation in annotations
            )
            assumes_output = any(
                annotation.kind.value == "assume_output"
                for annotation in annotations
            )
            input_own_limits = set(own_limits)
            if assumes_input:
                input_own_limits.add("assumed_context")
            input_limits.append(
                RTAdapter._ordered_evidence_limits(limits | input_own_limits)
            )

            command_type = (
                command_types[index] if index < len(command_types) else None
            )
            output_own_limits = set(own_limits)
            if assumes_output or assumption_contexts[index] & {
                "variable_annotation",
                "file_annotation",
            }:
                output_own_limits.add("assumed_context")
            if assumes_input and (
                command_type is None
                or not isinstance(command_type.transform, Constant)
            ):
                output_own_limits.add("assumed_context")

            if command_type is not None and isinstance(
                command_type.transform, Constant
            ):
                limits = set(output_own_limits)
            else:
                limits.update(output_own_limits)
            output_limits.append(RTAdapter._ordered_evidence_limits(limits))
        return input_limits, output_limits

    @staticmethod
    def _model_evidence_limits(record: CommandModelCoverage) -> set[str]:
        if (
            not record.model_present
            or record.model_source == "generic_fallback"
            or record.resolution == "generic_fallback"
        ):
            return {"model_fallback"}
        if record.precision == "approximate":
            return {"model_approximation"}
        if (
            not record.invocation_supported
            or record.precision == "unverified"
            or not record.target_semantics
            or not record.invocation_rule
            or not record.precision_basis
        ):
            return {"unverified_model"}
        return set()

    @staticmethod
    def _ordered_evidence_limits(limits: set[str]) -> tuple[str, ...]:
        order = (
            "unknown_input",
            "model_approximation",
            "model_fallback",
            "assumed_context",
            "unverified_model",
        )
        return tuple(kind for kind in order if kind in limits)

    @staticmethod
    def _input_mismatch_evidence(
        diagnostic: EngineDiagnostic,
        error: object,
        evidence_limits: tuple[str, ...],
        command_names: Sequence[str],
    ) -> EngineDiagnostic:
        witness = getattr(error, "witness", None)
        actual = getattr(error, "actual", None)
        expected = getattr(error, "expected", None)
        witness_valid = bool(
            isinstance(witness, str)
            and actual is not None
            and expected is not None
            and actual.automaton.run(witness)
            and not expected.automaton.run(witness)
        )
        if not witness_valid and "unverified_model" not in evidence_limits:
            evidence_limits = RTAdapter._ordered_evidence_limits(
                set(evidence_limits) | {"unverified_model"}
            )
        command_index = diagnostic.command_index
        producer = command_names[command_index - 1] if command_index > 0 else None
        consumer = (
            command_names[command_index]
            if 0 <= command_index < len(command_names)
            else diagnostic.command
        )
        return replace(
            diagnostic,
            model_basis=(
                "fallback" if "model_fallback" in evidence_limits else "modeled"
            ),
            evidence=(
                "contract" if witness_valid and not evidence_limits else "potential"
            ),
            evidence_limits=evidence_limits,
            producer=producer,
            consumer=consumer,
        )

    def _decorate_format_assertion(
        self,
        diagnostic: EngineDiagnostic,
        actual: object,
        command_index: int,
        annotation: object | None,
        pipeline: object,
        command_streams: dict[int, tuple[object, object]],
        evidence_limits: tuple[str, ...],
        source_text: str,
        pipeline_start_line: int,
        command_nodes: Sequence[object],
        command_names: Sequence[str],
    ) -> EngineDiagnostic:
        invocation, _ = pipeline.commands[command_index]
        streams = command_streams.get(id(invocation))
        expected = None
        line = diagnostic.line
        if annotation is not None:
            line = self._command_annotation_line(
                source_text,
                pipeline_start_line,
                self._line_for_command(command_nodes, command_index),
                annotation,
            )
            if streams is not None:
                try:
                    from rt.regular_types.database.resolver import (
                        build_command_env,
                        resolve_annotation_pattern,
                    )

                    expected = resolve_annotation_pattern(
                        annotation.regex,
                        build_command_env(invocation, pipeline.env),
                        input=streams[0],
                    )
                except Exception:
                    expected = None
        if expected is None:
            evidence_limits = self._ordered_evidence_limits(
                set(evidence_limits) | {"unverified_model"}
            )
        return self._assertion_evidence(
            replace(diagnostic, line=line),
            actual,
            expected,
            diagnostic.witness or "",
            evidence_limits,
            command_names,
        )

    def _decorate_contains_assertion(
        self,
        diagnostic: EngineDiagnostic,
        error: object,
        pipeline: object,
        command_streams: dict[int, tuple[object, object]],
        input_limits: Sequence[tuple[str, ...]],
        output_limits: Sequence[tuple[str, ...]],
        source_text: str,
        pipeline_start_line: int,
        command_nodes: Sequence[object],
        command_names: Sequence[str],
        used_annotations: dict[int, set[int]],
    ) -> EngineDiagnostic:
        from rt.type_checking.annotations import CommandAnnotationKind

        command_index = error.cmd_idx
        invocation, annotations = pipeline.commands[command_index]
        streams = command_streams.get(id(invocation))
        candidates = [
            annotation
            for annotation in annotations
            if annotation.regex == error.pattern
            and annotation.kind
            in {
                CommandAnnotationKind.ASSERT_INPUT_CONTAINS,
                CommandAnnotationKind.ASSERT_OUTPUT_CONTAINS,
            }
        ]
        used = used_annotations.setdefault(command_index, set())
        selected = None
        for annotation in candidates:
            if streams is None:
                continue
            candidate_stream = (
                streams[0]
                if annotation.kind == CommandAnnotationKind.ASSERT_INPUT_CONTAINS
                else streams[1]
            )
            if candidate_stream is error.stream and id(annotation) not in used:
                selected = annotation
                break
        if selected is None:
            selected = next(
                (annotation for annotation in candidates if id(annotation) not in used),
                candidates[0] if candidates else None,
            )

        line = diagnostic.line
        expected = None
        if selected is not None:
            used.add(id(selected))
            line = self._command_annotation_line(
                source_text,
                pipeline_start_line,
                self._line_for_command(command_nodes, command_index),
                selected,
            )
            if streams is not None:
                try:
                    from rt.regular_types.database.resolver import (
                        build_command_env,
                        resolve_annotation_pattern,
                    )

                    expected = resolve_annotation_pattern(
                        selected.regex,
                        build_command_env(invocation, pipeline.env),
                        input=streams[0],
                    )
                except Exception:
                    expected = None

        if selected is None:
            evidence_limits = self._ordered_evidence_limits(
                set(input_limits[command_index])
                | set(output_limits[command_index])
                | {"unverified_model"}
            )
        elif selected.kind == CommandAnnotationKind.ASSERT_INPUT_CONTAINS:
            evidence_limits = input_limits[command_index]
        else:
            evidence_limits = output_limits[command_index]
        if expected is None:
            evidence_limits = self._ordered_evidence_limits(
                set(evidence_limits) | {"unverified_model"}
            )
        return self._assertion_evidence(
            replace(diagnostic, line=line),
            error.stream,
            expected,
            error.witness,
            evidence_limits,
            command_names,
            expected_contains_actual=True,
        )

    @staticmethod
    def _assertion_evidence(
        diagnostic: EngineDiagnostic,
        actual: object,
        expected: object | None,
        witness: str,
        evidence_limits: tuple[str, ...],
        command_names: Sequence[str],
        expected_contains_actual: bool = False,
    ) -> EngineDiagnostic:
        if expected_contains_actual:
            witness_valid = bool(
                expected is not None
                and expected.automaton.run(witness)
                and not actual.automaton.run(witness)
            )
        else:
            witness_valid = bool(
                expected is not None
                and actual.automaton.run(witness)
                and not expected.automaton.run(witness)
            )
        if not witness_valid and "unverified_model" not in evidence_limits:
            evidence_limits = RTAdapter._ordered_evidence_limits(
                set(evidence_limits) | {"unverified_model"}
            )
        command_index = diagnostic.command_index
        producer = command_names[command_index - 1] if command_index > 0 else None
        consumer = (
            command_names[command_index]
            if 0 <= command_index < len(command_names)
            else diagnostic.command
        )
        return replace(
            diagnostic,
            model_basis=(
                "fallback" if "model_fallback" in evidence_limits else "modeled"
            ),
            evidence=(
                "contract" if witness_valid and not evidence_limits else "potential"
            ),
            evidence_limits=evidence_limits,
            producer=producer,
            consumer=consumer,
        )

    def _command_model_records(
        self,
        commands: Sequence[tuple[object, object]],
        command_nodes: Sequence[object],
    ) -> tuple[list[CommandModelCoverage], bool]:
        from rt.regular_types.database import registry

        registry._populate_cache()
        records: list[CommandModelCoverage] = []
        model_resource_error = False
        for index, (invocation, _) in enumerate(commands):
            model_key = registry._cache_key(invocation)
            resolver = registry._cache.get(model_key)
            source = self._resolver_source(model_key, resolver)
            spec = COMMAND_MODEL_SUPPORT.get(model_key)
            options = option_shapes(invocation)
            operands = tuple(operand.name for operand in invocation.operand_list)
            variant, reason = match_invocation(model_key, options, operands)

            if resolver is None and (
                spec is not None or source.endswith("_unloaded")
            ):
                model_resource_error = True
                resolution = "model_resource_error"
                reason = "model_resource_error"
            else:
                resolution = "not_run"

            source_matches_catalog = spec is None or source == spec.source
            model_hash_matches_catalog = True
            if spec is not None and source_matches_catalog and resolver is not None:
                try:
                    model_hash_matches_catalog = (
                        self._model_source_digest(model_key, spec.source)
                        == spec.source_sha256
                    )
                except OSError:
                    model_hash_matches_catalog = False
                if not model_hash_matches_catalog:
                    model_resource_error = True
                    resolution = "model_resource_error"
            invocation_supported = bool(
                resolver is not None
                and variant is not None
                and source_matches_catalog
                and model_hash_matches_catalog
            )
            if resolver is not None and not source_matches_catalog:
                reason = "model_source_unverified"
            elif not model_hash_matches_catalog:
                reason = "model_resource_error"

            target_semantics = None
            invocation_rule = None
            precision_basis = None
            precision = "unverified"
            if spec is not None:
                target_semantics = (
                    variant.target_semantics
                    if variant is not None
                    else spec.target_semantics
                )
                invocation_rule = (
                    variant.invocation_rule
                    if variant is not None
                    else spec.invocation_rule
                )
                precision_basis = (
                    variant.precision_basis
                    if variant is not None
                    else spec.precision_basis
                )
            if invocation_supported and variant is not None:
                precision = variant.precision

            command = invocation.cmd_name
            safe_command = command if len(command) <= 128 else "<long-command>"
            safe_key = model_key if len(model_key) <= 128 else "<long-model-key>"
            records.append(
                CommandModelCoverage(
                    command_index=index,
                    command=safe_command,
                    line=self._line_for_command(command_nodes, index),
                    model_key=safe_key,
                    model_source=source,
                    model_present=resolver is not None,
                    invocation_supported=invocation_supported,
                    resolution=resolution,
                    precision=precision,
                    target_semantics=target_semantics,
                    invocation_rule=invocation_rule,
                    precision_basis=precision_basis,
                    invocation_reason=None if invocation_supported else reason,
                    parsed_options=options,
                    operand_shapes=tuple(
                        operand_shape(operand) for operand in operands
                    ),
                )
            )
        return records, model_resource_error

    @staticmethod
    def _resolver_source(model_key: str, resolver: object | None) -> str:
        if resolver is not None:
            module = type(resolver).__module__
            if module.startswith("rt.regular_types.database.extended."):
                return "rt_extended_python"
            if (
                module == "rt.regular_types.database.resolver"
                and RTAdapter._model_resource_exists("basic", model_key, ".yaml")
            ):
                return "rt_basic_yaml"
            return "runtime_override"
        if RTAdapter._model_resource_exists("basic", model_key, ".yaml"):
            return "rt_basic_yaml_unloaded"
        if RTAdapter._model_resource_exists("extended", model_key, ".py"):
            return "rt_extended_python_unloaded"
        return "generic_fallback"

    @staticmethod
    def _model_resource_exists(package: str, model_key: str, suffix: str) -> bool:
        if not re.fullmatch(r"[A-Za-z0-9_.+\-\[\]]{1,128}", model_key):
            return False
        if package == "extended" and model_key.startswith("_"):
            return False
        resource_package = f"rt.regular_types.database.{package}"
        return files(resource_package).joinpath(f"{model_key}{suffix}").is_file()

    def _model_source_digest(self, model_key: str, source: str) -> str:
        cache_key = (source, model_key)
        digest = self._model_source_hashes.get(cache_key)
        if digest is not None:
            return digest
        if source == "rt_basic_yaml":
            package, suffix = "basic", ".yaml"
        elif source == "rt_extended_python":
            package, suffix = "extended", ".py"
        else:
            raise ValueError("unsupported RT model source")
        resource = files(f"rt.regular_types.database.{package}").joinpath(
            f"{model_key}{suffix}"
        )
        digest = hashlib.sha256(resource.read_bytes()).hexdigest()
        self._model_source_hashes[cache_key] = digest
        return digest

    @staticmethod
    @contextmanager
    def _track_model_resolver_fallbacks(
        invocations: Sequence[object],
        fallback_exceptions: dict[int, str],
    ) -> Iterator[None]:
        from rt.regular_types.database import registry

        with _MODEL_RESOLUTION_LOCK:
            patched: dict[int, tuple[object, object]] = {}
            try:
                for invocation in invocations:
                    resolver = registry._cache.get(registry._cache_key(invocation))
                    if resolver is None or id(resolver) in patched:
                        continue
                    original_resolve = resolver.resolve

                    def tracked_resolve(
                        current_invocation: object,
                        annotations: object,
                        env: object,
                        heuristic_rules: object = None,
                        *,
                        original: object = original_resolve,
                    ) -> object:
                        try:
                            return original(  # type: ignore[operator]
                                current_invocation,
                                annotations,
                                env,
                                heuristic_rules,
                            )
                        except Exception as error:
                            fallback_exceptions[id(current_invocation)] = type(
                                error
                            ).__name__
                            raise

                    resolver.resolve = tracked_resolve
                    patched[id(resolver)] = (resolver, original_resolve)
                yield
            finally:
                for resolver, original_resolve in patched.values():
                    resolver.resolve = original_resolve

    @staticmethod
    @contextmanager
    def _track_command_types(
        command_types: list[object],
        command_streams: dict[int, tuple[object, object]],
    ) -> Iterator[None]:
        from rt.regular_types.database import registry
        from rt.regular_types.database.resolver import (
            build_command_env,
            resolve_annotation_pattern,
        )
        from rt.type_checking.annotations import CommandAnnotationKind

        with _MODEL_RESOLUTION_LOCK:
            original_get_type = registry.get_type

            def tracked_get_type(*args: object, **kwargs: object) -> object:
                command_type = original_get_type(*args, **kwargs)
                invocation = args[0] if args else kwargs["invocation"]
                annotations = args[1] if len(args) > 1 else kwargs.get(
                    "user_annotations", ()
                )
                env_annotations = args[2] if len(args) > 2 else kwargs.get(
                    "env_annotations"
                )
                output_assumption = next(
                    (
                        annotation
                        for annotation in reversed(annotations or ())
                        if annotation.kind == CommandAnnotationKind.ASSUME_OUTPUT
                    ),
                    None,
                )
                original_apply = command_type.apply

                def tracked_apply(
                    input_stream: object,
                    holes: object,
                    *,
                    original: object = original_apply,
                    current_invocation: object = invocation,
                    assumption: object | None = output_assumption,
                    current_env: object = env_annotations,
                ) -> object:
                    if assumption is None:
                        output_stream = original(input_stream, holes)
                    else:
                        output_stream = resolve_annotation_pattern(
                            assumption.regex,
                            build_command_env(current_invocation, current_env),
                            input=input_stream,
                        )
                    command_streams[id(current_invocation)] = (
                        input_stream,
                        output_stream,
                    )
                    return output_stream

                object.__setattr__(command_type, "apply", tracked_apply)
                command_types.append(command_type)
                return command_type

            registry.get_type = tracked_get_type
            try:
                yield
            finally:
                registry.get_type = original_get_type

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

    def _record_blocked_concretization(
        self,
        path: str,
        script: Path,
        reason: str = "disabled",
    ) -> None:
        self._blocked_concretizations.append((path, script, reason))

    def _concretization_events(self, source_text: str) -> list[CoverageEvent]:
        messages = {
            "disabled": "file concretization is disabled for this scan",
            "unreferenced": "the concretization target is not referenced by a command",
            "file_unavailable": "the concretization target could not be read",
            "path_outside_workspace": "the concretization target resolves outside the workspace",
            "not_regular_file": "the concretization target is not a regular file",
            "file_too_large": "the concretization target exceeds the size limit",
        }
        events: list[CoverageEvent] = []
        for concretized_path, _, reason in self._blocked_concretizations:
            line = self._concretization_line(source_text, concretized_path)
            events.append(
                CoverageEvent(
                    kind="concretization_unavailable",
                    line=line,
                    message=messages.get(
                        reason,
                        "the concretization target could not be used",
                    ),
                    reason=reason,
                )
            )
        return events

    def _used_concretization_events(
        self,
        source_text: str,
    ) -> list[CoverageEvent]:
        return [
            CoverageEvent(
                kind="assumed_context",
                line=self._concretization_line(source_text, path_value),
                message=(
                    "analysis uses bounded contents from workspace file "
                    f"{relative_path}"
                ),
                reason="concretized_file",
            )
            for path_value, relative_path in self._used_concretizations
        ]

    @staticmethod
    def _install_raw_witness_patch() -> None:
        import rt.constants as rt_constants
        import rt.regular_types.stream_type as stream_type_module
        from rt.java_api import RegExp
        from rt.regex import PosixClass
        from rt.regular_types.stream_type import StreamType

        corrected_no_newline = RegExp(f"[^{chr(10)}]*").toAutomaton()
        rt_constants.NO_NEWLINE_AUTOMATON = corrected_no_newline
        stream_type_module.NO_NEWLINE_AUTOMATON = corrected_no_newline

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
                corrected_no_newline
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
    def _diagnostic_column(
        source_text: str,
        diagnostic_line: int | None,
        command_line: int | None,
    ) -> int | None:
        if (
            diagnostic_line is None
            or diagnostic_line == command_line
            or diagnostic_line < 1
        ):
            return None
        lines = source_text.splitlines()
        if diagnostic_line > len(lines):
            return None
        marker = lines[diagnostic_line - 1].find("#")
        return marker + 1 if marker >= 0 else None

    @staticmethod
    def _concretization_line(source_text: str, path: str | None = None) -> int | None:
        for line_number, line in enumerate(source_text.splitlines(), start=1):
            if "@concretize" in line and (path is None or path in line):
                return line_number
        return None

    @staticmethod
    def _regex(stream_type: object) -> str | None:
        return stream_type.regex
