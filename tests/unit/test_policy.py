from __future__ import annotations

from rtcheck.config import EffectiveConfig
from rtcheck.policy import apply_policy, visible_diagnostics
from rtcheck.result import (
    EngineDiagnostic,
    FileFailure,
    FileStatus,
    RunError,
    ScanReport,
    ScanResult,
)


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


def test_rule_off_removes_diagnostic_and_does_not_override_coverage_events() -> None:
    report = checked_report()
    config = EffectiveConfig(rules=(("RTC001", "off"),))

    updated, exit_code = apply_policy(report, config)

    assert exit_code == 0
    assert visible_diagnostics(updated.files[0].diagnostics, config) == ()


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
