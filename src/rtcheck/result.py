"""File and report types shared by the RT adapter and future CLI layers."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class FileStatus(StrEnum):
    CHECKED = "checked"
    PARTIAL = "partial"
    NO_PIPELINE = "no_pipeline"
    FAILED = "failed"


@dataclass(frozen=True)
class ScanPlan:
    workspace: Path
    paths: tuple[Path, ...]
    excluded_count: int = 0
    run_errors: tuple[RunError, ...] = ()


@dataclass(frozen=True)
class FileFailure:
    code: str
    message: str


@dataclass(frozen=True)
class CoverageEvent:
    kind: str
    line: int | None = None
    command: str | None = None
    message: str | None = None
    reason: str | None = None
    occurrences: int = 1


@dataclass(frozen=True)
class ParsedOptionShape:
    name: str
    has_argument: bool
    argument_shape: str | None = None


@dataclass(frozen=True)
class CommandModelCoverage:
    command_index: int
    command: str
    line: int | None
    model_key: str
    model_source: str
    model_present: bool
    invocation_supported: bool
    resolution: str
    precision: str
    invocation_reason: str | None = None
    target_semantics: str | None = None
    invocation_rule: str | None = None
    precision_basis: str | None = None
    parsed_options: tuple[ParsedOptionShape, ...] = ()
    operand_shapes: tuple[str, ...] = ()
    fallback_exception: str | None = None


@dataclass(frozen=True)
class EngineDiagnostic:
    kind: str
    command_index: int
    command: str
    line: int | None
    message: str
    model_basis: str = "modeled"
    evidence: str = "potential"
    evidence_limits: tuple[str, ...] = ()
    column: int | None = None
    producer: str | None = None
    consumer: str | None = None
    witness: str | None = None
    actual_type: str | None = None
    expected_type: str | None = None


@dataclass(frozen=True)
class ScanResult:
    path: str
    status: FileStatus
    pipelines_found: int | None
    pipelines_checked: int | None
    diagnostics: tuple[EngineDiagnostic, ...] = ()
    coverage_events: tuple[CoverageEvent, ...] = ()
    failure: FileFailure | None = None
    environment_dependent: bool = False
    model_coverage: tuple[CommandModelCoverage, ...] = ()
    model_coverage_omitted: int = 0


@dataclass(frozen=True)
class RunError:
    code: str
    message: str
    path: str | None = None


@dataclass(frozen=True)
class ScanReport:
    files: tuple[ScanResult, ...]
    excluded_count: int = 0
    run_errors: tuple[RunError, ...] = ()
