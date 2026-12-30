from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from rtcheck.config import EffectiveConfig
from rtcheck.policy import apply_policy, visible_diagnostics
from rtcheck.result import (
    CoverageEvent,
    EngineDiagnostic,
    FileFailure,
    FileStatus,
    RunError,
    ScanReport,
    ScanResult,
)
from rtcheck.rt_adapter import RTAdapter


def mismatch() -> EngineDiagnostic:
    return EngineDiagnostic(
        kind="input_mismatch",
        command_index=1,
        command="cat",
        line=4,
        message="cat input does not satisfy its RT model",
        witness="abc",
    )


def checked_report() -> ScanReport:
    return ScanReport(
        files=(
            ScanResult(
                path="deploy.sh",
                status=FileStatus.CHECKED,
                pipelines_found=1,
                pipelines_checked=1,
                diagnostics=(mismatch(),),
            ),
        )
    )


def test_raw_engine_diagnostic_is_a_warning_until_user_changes_the_threshold() -> None:
    report = checked_report()

    default_report, default_exit = apply_policy(report, EffectiveConfig())
    strict_report, strict_exit = apply_policy(
        report, EffectiveConfig(fail_on="warning")
    )

    assert default_exit == 0
    assert strict_exit == 1
    assert visible_diagnostics(default_report.files[0].diagnostics, EffectiveConfig())[0][2] == "warning"
    assert strict_report.files == report.files


@pytest.mark.parametrize(
    ("diagnostic", "default_severity", "default_exit", "strict_exit"),
    [
        (mismatch(), "warning", 0, 1),
        (
            replace(
                mismatch(), evidence="contract", evidence_limits=(),
                model_basis="modeled",
            ),
            "error",
            1,
            1,
        ),
        (
            EngineDiagnostic(
                kind="assertion_violation",
                command_index=0,
                command="echo",
                line=1,
                message="output assertion failed",
                evidence="contract",
            ),
            "warning",
            0,
            1,
        ),
        (
            EngineDiagnostic(
                kind="heuristic_violation",
                command_index=1,
                command="echo",
                line=1,
                message="heuristic hint",
                evidence="heuristic",
            ),
            "warning",
            0,
            1,
        ),
    ],
    ids=["potential-contract", "verified-contract", "assertion", "heuristic"],
)
def test_default_severity_and_fail_on_threshold_matrix(
    diagnostic: EngineDiagnostic,
    default_severity: str,
    default_exit: int,
    strict_exit: int,
) -> None:
    report = ScanReport(
        files=(
            ScanResult(
                path="deploy.sh",
                status=FileStatus.CHECKED,
                pipelines_found=1,
                pipelines_checked=1,
                diagnostics=(diagnostic,),
            ),
        )
    )

    default_updated, actual_default_exit = apply_policy(report, EffectiveConfig())
    _, actual_strict_exit = apply_policy(
        report, EffectiveConfig(fail_on="warning")
    )

    assert actual_default_exit == default_exit
    assert actual_strict_exit == strict_exit
    assert visible_diagnostics(
        default_updated.files[0].diagnostics, EffectiveConfig()
    )[0][2] == default_severity


def test_fail_on_none_keeps_diagnostics_visible_without_blocking() -> None:
    report = checked_report()
    config = EffectiveConfig(fail_on="none")

    updated, exit_code = apply_policy(report, config)

    assert exit_code == 0
    assert visible_diagnostics(updated.files[0].diagnostics, config) == (
        (mismatch(), "RTC001", "warning"),
    )


def test_rule_off_hides_diagnostic_without_weakening_coverage_policy() -> None:
    report = ScanReport(
        files=(
            ScanResult(
                path="unsupported.sh",
                status=FileStatus.PARTIAL,
                pipelines_found=1,
                pipelines_checked=0,
                diagnostics=(mismatch(),),
                coverage_events=(
                    CoverageEvent(kind="unmodeled_command", command="cat"),
                ),
            ),
        )
    )
    config = EffectiveConfig(
        fail_on_incomplete=True,
        rules=(("RTC001", "off"),),
    )

    updated, exit_code = apply_policy(report, config)

    assert exit_code == 2
    assert visible_diagnostics(updated.files[0].diagnostics, config) == ()
    assert updated.files[0].coverage_events == report.files[0].coverage_events


def test_verified_contract_blocks_by_default_and_explicit_rule_level_wins() -> None:
    contract = replace(
        mismatch(),
        evidence="contract",
        evidence_limits=(),
        model_basis="modeled",
    )
    report = ScanReport(
        files=(
            ScanResult(
                path="deploy.sh",
                status=FileStatus.CHECKED,
                pipelines_found=1,
                pipelines_checked=1,
                diagnostics=(contract,),
            ),
        )
    )

    default_report, default_exit = apply_policy(report, EffectiveConfig())
    warning_report, warning_exit = apply_policy(
        report,
        EffectiveConfig(fail_on="error", rules=(("RTC001", "warning"),)),
    )

    assert default_exit == 1
    assert visible_diagnostics(
        default_report.files[0].diagnostics, EffectiveConfig()
    )[0][2] == "error"
    assert warning_exit == 0
    assert warning_report.files[0].diagnostics[0].evidence == "contract"


def test_failure_and_coverage_requirements_override_diagnostic_threshold() -> None:
    failed = ScanReport(
        files=(
            ScanResult(
                path="broken.sh",
                status=FileStatus.FAILED,
                pipelines_found=1,
                pipelines_checked=0,
                failure=FileFailure("parse_error", "invalid shell syntax"),
            ),
        )
    )
    partial = ScanReport(
        files=(
            ScanResult(
                path="unsupported.sh",
                status=FileStatus.PARTIAL,
                pipelines_found=1,
                pipelines_checked=0,
            ),
        )
    )

    _, failed_exit = apply_policy(failed, EffectiveConfig(fail_on="none"))
    _, partial_exit = apply_policy(
        partial,
        EffectiveConfig(fail_on="none", fail_on_incomplete=True),
    )
    required_report, required_exit = apply_policy(
        ScanReport(files=()),
        EffectiveConfig(require_checked_pipeline=True),
    )

    assert failed_exit == 2
    assert partial_exit == 2
    assert required_exit == 2
    assert required_report.run_errors == (
        RunError("no_checked_pipeline", "no pipeline was fully checked"),
    )


@pytest.mark.parametrize(
    "report",
    [
        ScanReport(files=()),
        ScanReport(
            files=(
                ScanResult(
                    path="plain.sh",
                    status=FileStatus.NO_PIPELINE,
                    pipelines_found=0,
                    pipelines_checked=0,
                ),
            )
        ),
    ],
    ids=["empty-selection", "zero-pipelines"],
)
def test_require_checked_pipeline_rejects_empty_selection_and_zero_pipelines(
    report: ScanReport,
) -> None:
    updated, exit_code = apply_policy(
        report,
        EffectiveConfig(require_checked_pipeline=True, fail_on="none"),
    )

    assert exit_code == 2
    assert updated.run_errors == (
        RunError("no_checked_pipeline", "no pipeline was fully checked"),
    )


def test_no_pipeline_is_success_without_a_checked_pipeline_requirement() -> None:
    report = ScanReport(
        files=(
            ScanResult(
                path="plain.sh",
                status=FileStatus.NO_PIPELINE,
                pipelines_found=0,
                pipelines_checked=0,
            ),
        )
    )

    updated, exit_code = apply_policy(report, EffectiveConfig())

    assert exit_code == 0
    assert updated.run_errors == ()


def test_runtime_failure_wins_over_incomplete_and_diagnostic_failures() -> None:
    report = ScanReport(
        files=(
            ScanResult(
                path="broken.sh",
                status=FileStatus.FAILED,
                pipelines_found=1,
                pipelines_checked=0,
                diagnostics=(
                    replace(
                        mismatch(),
                        evidence="contract",
                        evidence_limits=(),
                        model_basis="modeled",
                    ),
                ),
                failure=FileFailure("parse_error", "invalid shell syntax"),
            ),
            ScanResult(
                path="partial.sh",
                status=FileStatus.PARTIAL,
                pipelines_found=1,
                pipelines_checked=0,
            ),
        )
    )

    _, exit_code = apply_policy(
        report,
        EffectiveConfig(fail_on="warning", fail_on_incomplete=True),
    )

    assert exit_code == 2


class _Language:
    def __init__(self, accepted: set[str]) -> None:
        self.accepted = accepted

    def run(self, value: str) -> bool:
        return value in self.accepted


def _stream(*values: str) -> SimpleNamespace:
    return SimpleNamespace(automaton=_Language(set(values)))


def test_contract_evidence_requires_a_verified_witness_and_unrestricted_lineage() -> None:
    error = SimpleNamespace(
        witness="safe",
        actual=_stream("safe", "other"),
        expected=_stream("required"),
    )
    original = mismatch()

    contract = RTAdapter._input_mismatch_evidence(
        original, error, (), ("echo", "cat")
    )
    potential = RTAdapter._input_mismatch_evidence(
        original, error, ("unknown_input", "model_approximation"), ("echo", "cat")
    )

    assert contract.evidence == "contract"
    assert contract.evidence_limits == ()
    assert contract.producer == "echo"
    assert contract.consumer == "cat"
    assert potential.evidence == "potential"
    assert potential.evidence_limits == ("unknown_input", "model_approximation")


def test_invalid_counterexample_adds_an_unverified_model_limit() -> None:
    error = SimpleNamespace(
        witness="required",
        actual=_stream("safe", "other"),
        expected=_stream("required"),
    )

    diagnostic = RTAdapter._input_mismatch_evidence(
        mismatch(), error, (), ("echo", "cat")
    )

    assert diagnostic.evidence == "potential"
    assert diagnostic.evidence_limits == ("unverified_model",)


def test_fallback_in_dependency_chain_sets_fallback_model_basis() -> None:
    error = SimpleNamespace(
        witness="safe",
        actual=_stream("safe", "other"),
        expected=_stream("required"),
    )

    diagnostic = RTAdapter._input_mismatch_evidence(
        mismatch(), error, ("model_fallback",), ("echo", "cat")
    )

    assert diagnostic.model_basis == "fallback"
    assert diagnostic.evidence == "potential"


def test_first_stage_contract_has_no_upstream_producer() -> None:
    error = SimpleNamespace(
        witness="safe",
        actual=_stream("safe", "other"),
        expected=_stream("required"),
    )
    first_stage = EngineDiagnostic(
        kind="input_mismatch",
        command_index=0,
        command="cat",
        line=1,
        message="cat input does not satisfy its RT model",
    )

    diagnostic = RTAdapter._input_mismatch_evidence(
        first_stage, error, (), ("cat",)
    )

    assert diagnostic.producer is None
    assert diagnostic.consumer == "cat"
