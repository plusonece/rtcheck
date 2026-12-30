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
    MAX_MODEL_COVERAGE_RECORDS_PER_FILE,
    MAX_SOURCE_BYTES,
)
from rtcheck.model_support import (
    COMMAND_MODEL_SUPPORT,
    match_invocation,
    option_shapes,
    operand_shape,
)
from rtcheck.rt_isolation import install_default_guards


_MODEL_RESOLUTION_LOCK = RLock()
_AGGREGATED_MODEL_EVENT_KINDS = {
    "unmodeled_command",
    "model_resolution_fallback",
    "model_approximation",
}


class RTAdapter:
    """Own the RT process state and analyze one immutable script snapshot."""

    def __init__(self, temporary_directory: Path | None = None) -> None:
        self._temporary_directory = temporary_directory
        self._blocked_concretizations: list[tuple[str, Path]] = []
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
                self._check_pipeline(pipeline)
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
        try:
            with self._track_command_types(command_types):
                with self._track_model_resolver_fallbacks(
                    [invocation for invocation, _ in pipeline.commands],
                    fallback_exceptions,
                ):
                    errors = list(type_check(pipeline, heuristics=()))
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

        input_limits = self._input_limits_by_command(model_records, command_types)
        diagnostics: list[EngineDiagnostic] = []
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
            diagnostic = self._map_diagnostic(error, command_nodes, command_names)
            if isinstance(error, InputMismatchError):
                annotations = pipeline.commands[error.cmd_idx][1]
                if any(
                    annotation.kind == CommandAnnotationKind.ASSERT_INPUT
                    for annotation in annotations
                ):
                    diagnostic = replace(
                        diagnostic,
                        kind="assertion_violation",
                        message=(
                            f"{diagnostic.command} input violates an RT assertion"
                        ),
                    )
                else:
                    diagnostic = self._input_mismatch_evidence(
                        diagnostic,
                        error,
                        input_limits[error.cmd_idx],
                        command_names,
                    )
            diagnostics.append(diagnostic)

        return (
            diagnostics,
            events,
            model_records,
            not has_concretization
            and not resolution_fallback
            and not any(event.kind != "model_approximation" for event in events),
            None,
        )

    @staticmethod
    def _input_limits_by_command(
        model_records: Sequence[CommandModelCoverage],
        command_types: Sequence[object],
    ) -> list[tuple[str, ...]]:
        from rt.regular_types.stream_transform import Constant

        limits = {"unknown_input"}
        per_command: list[tuple[str, ...]] = []
        for index, record in enumerate(model_records):
            own_limits = RTAdapter._model_evidence_limits(record)
            per_command.append(
                RTAdapter._ordered_evidence_limits(limits | own_limits)
            )
            if index < len(command_types):
                command_type = command_types[index]
                if isinstance(command_type.transform, Constant):
                    limits = set(own_limits)
                else:
                    limits.update(own_limits)
            else:
                limits.update(own_limits)
        return per_command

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
    def _track_command_types(command_types: list[object]) -> Iterator[None]:
        from rt.regular_types.database import registry

        with _MODEL_RESOLUTION_LOCK:
            original_get_type = registry.get_type

            def tracked_get_type(*args: object, **kwargs: object) -> object:
                command_type = original_get_type(*args, **kwargs)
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
    def _concretization_line(source_text: str, path: str | None = None) -> int | None:
        for line_number, line in enumerate(source_text.splitlines(), start=1):
            if "@concretize" in line and (path is None or path in line):
                return line_number
        return None

    @staticmethod
    def _regex(stream_type: object) -> str | None:
        return stream_type.regex
