"""Apply the initial diagnostic and coverage thresholds to scan results."""

from __future__ import annotations

from dataclasses import replace

from rtcheck.config import EffectiveConfig
from rtcheck.result import EngineDiagnostic, FileStatus, RunError, ScanReport


RULE_ID_BY_KIND = {
    "input_mismatch": "RTC001",
    "assertion_violation": "RTC002",
    "contains_violation": "RTC002",
    "heuristic_violation": "RTC003",
}


def diagnostic_rule_id(diagnostic: EngineDiagnostic) -> str | None:
    return RULE_ID_BY_KIND.get(diagnostic.kind)


def diagnostic_severity(
    diagnostic: EngineDiagnostic,
    config: EffectiveConfig,
) -> str | None:
    rule_id = diagnostic_rule_id(diagnostic)
    if rule_id is None:
        return "warning"
    default = (
        "error"
        if rule_id == "RTC001"
        and diagnostic.evidence == "contract"
        and diagnostic.model_basis == "modeled"
        and not diagnostic.evidence_limits
        else "warning"
    )
    return config.rules_dict().get(rule_id, default)


def apply_policy(
    report: ScanReport,
    config: EffectiveConfig,
) -> tuple[ScanReport, int]:
    """Return the report with coverage requirements and its CLI exit code."""
    updated = report
    if config.require_checked_pipeline and not any(
        (result.pipelines_checked or 0) > 0 for result in report.files
    ):
        updated = replace(
            report,
            run_errors=report.run_errors
            + (
                RunError(
                    code="no_checked_pipeline",
                    message="no pipeline was fully checked",
                ),
            ),
        )

    if updated.run_errors or any(
        result.status == FileStatus.FAILED for result in updated.files
    ):
        return updated, 2
    if config.fail_on_incomplete and any(
        result.status == FileStatus.PARTIAL for result in updated.files
    ):
        return updated, 2

    for result in updated.files:
        for diagnostic in result.diagnostics:
            severity = diagnostic_severity(diagnostic, config)
            if severity == "off" or config.fail_on == "none":
                continue
            if config.fail_on == "warning" and severity in {"warning", "error"}:
                return updated, 1
            if config.fail_on == "error" and severity == "error":
                return updated, 1
    return updated, 0


def visible_diagnostics(
    result_diagnostics: tuple[EngineDiagnostic, ...],
    config: EffectiveConfig,
) -> tuple[tuple[EngineDiagnostic, str | None, str], ...]:
    visible = []
    for diagnostic in result_diagnostics:
        rule_id = diagnostic_rule_id(diagnostic)
        severity = diagnostic_severity(diagnostic, config)
        if severity == "off":
            continue
        visible.append((diagnostic, rule_id, severity or "warning"))
    return tuple(visible)
