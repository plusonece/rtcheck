from __future__ import annotations

import json
import hashlib
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

from jsonschema import Draft202012Validator

from rtcheck.config import EffectiveConfig
from rtcheck.report import (
    MAX_GITHUB_ANNOTATIONS,
    render_config_error_json,
    render_github,
    render_json,
    render_text,
)
from rtcheck.result import (
    EngineDiagnostic,
    FileFailure,
    FileStatus,
    RunError,
    ScanReport,
    ScanResult,
)


def report_validator() -> Draft202012Validator:
    schema_path = Path(__file__).parents[2] / "schemas" / "scan-report-v1.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def rtcheck_executable() -> Path:
    executable = Path(sys.executable).parent / "rtcheck"
    assert executable.is_file()
    return executable


def run_cli(directory: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(rtcheck_executable()), *arguments],
        capture_output=True,
        check=False,
        cwd=directory,
        env=os.environ.copy(),
        text=True,
    )


def test_cli_scans_one_real_file_and_emits_one_json_report(tmp_path: Path) -> None:
    script = tmp_path / "deploy.sh"
    script.write_text(
        '# @assert_output "echo abc" : "def"\necho abc | echo done\n',
        encoding="utf-8",
    )

    completed = run_cli(tmp_path, "--format", "json", "deploy.sh")

    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""
    report = json.loads(completed.stdout)
    report_validator().validate(report)
    assert report["schema_version"] == 1
    assert report["summary"]["selected"] == 1
    assert report["summary"]["checked"] == 1
    assert report["summary"]["model_coverage"]["records"] == 2
    assert report["summary"]["model_coverage"]["invocations_supported"] == 2
    assert report["summary"]["coverage_event_counts"] == {}
    diagnostic = next(
        item
        for item in report["files"][0]["diagnostics"]
        if item["rule_id"] == "RTC002"
    )
    assert diagnostic["rule_id"] == "RTC002"
    assert diagnostic["severity"] == "warning"
    assert diagnostic["witness"] == "abc"
    assert report["exit_code"] == 0

    text = run_cli(tmp_path, "deploy.sh")
    assert text.returncode == 0
    assert "deploy.sh:1" in text.stdout
    assert "counterexample: 'abc'" in text.stdout
    assert "2 invocation shape(s) verified" in text.stdout


def test_cli_reports_present_but_unverified_command_models(
    tmp_path: Path,
) -> None:
    (tmp_path / "deploy.sh").write_text("echo abc | cat\n", encoding="utf-8")

    completed = run_cli(tmp_path, "--format", "json", "deploy.sh")

    assert completed.returncode == 0
    report = json.loads(completed.stdout)
    file_result = report["files"][0]
    assert file_result["status"] == "partial"
    assert file_result["pipelines_checked"] == 0
    assert file_result["model_coverage"][1]["model_present"] is True
    assert file_result["model_coverage"][1]["invocation_supported"] is False
    diagnostic = file_result["diagnostics"][0]
    assert diagnostic["rule_id"] == "RTC001"
    assert diagnostic["model_basis"] == "modeled"
    assert diagnostic["evidence"] == "potential"
    assert diagnostic["evidence_limits"] == ["unverified_model"]
    assert diagnostic["producer"] == "echo"
    assert diagnostic["consumer"] == "cat"
    assert report["summary"]["coverage_event_counts"] == {"unmodeled_command": 1}
    assert report["summary"]["model_coverage"] == {
        "records": 2,
        "omitted": 0,
        "models_present": 2,
        "invocations_supported": 1,
        "exact": 1,
        "approximate": 0,
        "unverified": 1,
        "generic_fallbacks": 0,
    }


def test_cli_keeps_approximation_as_checked_coverage(tmp_path: Path) -> None:
    (tmp_path / "deploy.sh").write_text(
        'echo "$VALUE" | echo "$OTHER"\n',
        encoding="utf-8",
    )

    completed = run_cli(
        tmp_path,
        "--format",
        "json",
        "--fail-on-incomplete",
        "deploy.sh",
    )

    assert completed.returncode == 0
    report = json.loads(completed.stdout)
    file_result = report["files"][0]
    assert file_result["status"] == "checked"
    assert file_result["pipelines_checked"] == 1
    assert file_result["coverage_events"][0]["kind"] == "model_approximation"
    assert file_result["coverage_events"][0]["occurrences"] == 2
    assert report["summary"]["coverage_event_counts"] == {
        "model_approximation": 2
    }


def test_cli_applies_thresholds_and_rule_overrides(tmp_path: Path) -> None:
    (tmp_path / "deploy.sh").write_text(
        '# @assert_output "echo abc" : "def"\necho abc | echo done\n',
        encoding="utf-8",
    )
    (tmp_path / "rtcheck.toml").write_text(
        '[rules]\nRTC002 = "off"\n',
        encoding="utf-8",
    )

    suppressed = run_cli(tmp_path, "--format", "json", "deploy.sh")
    assert suppressed.returncode == 0
    suppressed_diagnostics = json.loads(suppressed.stdout)["files"][0][
        "diagnostics"
    ]
    assert [item["rule_id"] for item in suppressed_diagnostics] == ["RTC003"]

    (tmp_path / "rtcheck.toml").unlink()
    blocking = run_cli(
        tmp_path,
        "--format",
        "json",
        "--fail-on",
        "warning",
        "deploy.sh",
    )
    assert blocking.returncode == 1
    assert json.loads(blocking.stdout)["exit_code"] == 1


def test_cli_reports_independent_heuristics_and_can_hide_them_without_changing_assertions(
    tmp_path: Path,
) -> None:
    script = tmp_path / "deploy.sh"
    script.write_text(
        '# @assert_output "echo done" : "different"\n'
        "echo abc | echo done\n",
        encoding="utf-8",
    )

    visible = run_cli(tmp_path, "--format", "json", "deploy.sh")
    assert visible.returncode == 0
    visible_diagnostics = json.loads(visible.stdout)["files"][0]["diagnostics"]
    assert [item["rule_id"] for item in visible_diagnostics] == ["RTC003", "RTC002"]
    assert visible_diagnostics[0]["severity"] == "warning"
    assert visible_diagnostics[0]["evidence"] == "heuristic"

    (tmp_path / "rtcheck.toml").write_text(
        '[rules]\nRTC003 = "off"\n',
        encoding="utf-8",
    )
    hidden = run_cli(tmp_path, "--format", "json", "deploy.sh")
    assert hidden.returncode == 0
    hidden_diagnostics = json.loads(hidden.stdout)["files"][0]["diagnostics"]
    assert [item["rule_id"] for item in hidden_diagnostics] == ["RTC002"]
    assert hidden_diagnostics[0]["kind"] == "assertion_violation"


def test_cli_reports_invalid_config_as_json_without_starting_the_worker(
    tmp_path: Path,
) -> None:
    (tmp_path / "rtcheck.toml").write_text("unknown_option = true\n", encoding="utf-8")
    (tmp_path / "deploy.sh").write_text("echo abc | cat\n", encoding="utf-8")

    completed = run_cli(tmp_path, "--format", "json", "deploy.sh")

    assert completed.returncode == 2
    report = json.loads(completed.stdout)
    assert report["run_errors"][0]["code"] == "config_error"
    assert completed.stderr == ""


def test_cli_renders_escaped_github_annotations(tmp_path: Path) -> None:
    path = tmp_path / "deploy,%:notes.sh"
    path.write_text(
        '# @assert_output "echo abc" : "different"\n'
        "echo abc | echo done\n",
        encoding="utf-8",
    )

    github = run_cli(tmp_path, "--format", "github", path.name)

    assert github.returncode == 0
    assert github.stderr == ""
    assert "::warning file=deploy%2C%25%3Anotes.sh,line=1,col=1,title=RTCheck RTC002::" in github.stdout
    assert "::warning file=deploy%2C%25%3Anotes.sh,line=2,title=RTCheck RTC003::" in github.stdout
    assert "counterexample: abc" in github.stdout


def test_json_v1_schema_accepts_success_blocking_partial_failure_and_interruption(
    tmp_path: Path,
) -> None:
    validator = report_validator()
    cases = (
        ("echo one | echo two\n", (), 0, "checked"),
        ("echo plain\n", (), 0, "no_pipeline"),
        (
            '# @assert_output "echo abc" : "different"\necho abc | echo done\n',
            ("--fail-on", "warning"),
            1,
            "checked",
        ),
        ("echo abc | cat\n", (), 0, "partial"),
        ("echo abc |\n", (), 2, "failed"),
    )

    for index, (source, arguments, exit_code, status) in enumerate(cases):
        path = tmp_path / f"case-{index}.sh"
        path.write_text(source, encoding="utf-8")
        completed = run_cli(tmp_path, "--format", "json", *arguments, path.name)
        report = json.loads(completed.stdout)

        assert completed.returncode == exit_code
        assert report["files"][0]["status"] == status
        validator.validate(report)

    interrupted = render_json(
        ScanReport(
            files=(),
            run_errors=(RunError("interrupted", "scan interrupted"),),
        ),
        EffectiveConfig(),
        tmp_path,
        None,
        130,
    )
    interrupted_report = json.loads(interrupted)
    assert interrupted_report["exit_code"] == 130
    validator.validate(interrupted_report)
    validator.validate(json.loads(render_config_error_json("invalid project config")))


def test_reports_keep_raw_json_strings_and_escape_terminal_and_workflow_controls(
    tmp_path: Path,
) -> None:
    control_text = "NUL:\x00 tab:\t CR:\r LF:\n ESC:\x1b percent:%"
    report = ScanReport(
        files=(
            ScanResult(
                path="deploy,\n100%:notes.sh",
                status=FileStatus.CHECKED,
                pipelines_found=1,
                pipelines_checked=1,
                diagnostics=(
                    EngineDiagnostic(
                        kind="assertion_violation",
                        command_index=0,
                        command="echo",
                        line=2,
                        column=3,
                        message=control_text,
                        witness=control_text,
                    ),
                ),
            ),
        )
    )
    config = EffectiveConfig()

    machine = json.loads(render_json(report, config, tmp_path, None, 0))
    rendered_text = render_text(report, config, 0)
    rendered_github = render_github(report, config, 0)

    assert machine["files"][0]["path"] == "deploy,\n100%:notes.sh"
    assert machine["files"][0]["diagnostics"][0]["message"] == control_text
    assert machine["files"][0]["diagnostics"][0]["witness"] == control_text
    assert machine["files"][0]["diagnostics"][0]["column"] == 3
    for raw_control in ("\x00", "\t", "\r", "\x1b"):
        assert raw_control not in rendered_text
        assert raw_control not in rendered_github
    assert "file=deploy%2C%0A100%25%3Anotes.sh" in rendered_github
    assert "NUL:\\x00 tab:\\t CR:%0D LF:%0A ESC:\\x1b percent:%25" in rendered_github


def test_github_annotation_limit_keeps_every_remaining_result_in_logs() -> None:
    diagnostic = EngineDiagnostic(
        kind="heuristic_violation",
        command_index=0,
        command="echo",
        line=1,
        message="hint",
        evidence="heuristic",
    )
    report = ScanReport(
        files=(
            ScanResult(
                path="many.sh",
                status=FileStatus.CHECKED,
                pipelines_found=1,
                pipelines_checked=1,
                diagnostics=(diagnostic,) * (MAX_GITHUB_ANNOTATIONS + 2),
            ),
        )
    )

    rendered = render_github(report, EffectiveConfig(), 0)

    assert rendered.count("::warning ") == MAX_GITHUB_ANNOTATIONS
    assert "2 additional result(s) are listed below." in rendered
    assert rendered.count("warning: many.sh: hint") == 2


def test_json_v1_summary_preserves_file_and_pipeline_count_invariants(
    tmp_path: Path,
) -> None:
    report = ScanReport(
        excluded_count=2,
        files=(
            ScanResult(
                path="checked.sh",
                status=FileStatus.CHECKED,
                pipelines_found=2,
                pipelines_checked=2,
            ),
            ScanResult(
                path="partial.sh",
                status=FileStatus.PARTIAL,
                pipelines_found=3,
                pipelines_checked=1,
            ),
            ScanResult(
                path="plain.sh",
                status=FileStatus.NO_PIPELINE,
                pipelines_found=0,
                pipelines_checked=0,
            ),
            ScanResult(
                path="broken.sh",
                status=FileStatus.FAILED,
                pipelines_found=None,
                pipelines_checked=None,
                failure=FileFailure("parse_error", "invalid shell syntax"),
            ),
        ),
    )

    output = json.loads(render_json(report, EffectiveConfig(), tmp_path, None, 2))
    summary = output["summary"]

    assert summary["selected"] == 4
    assert sum(
        summary[key] for key in ("checked", "partial", "no_pipeline", "failed")
    ) == summary["selected"]
    assert summary["pipelines_found"] == 5
    assert summary["pipelines_checked"] == 3
    assert 0 <= summary["pipelines_checked"] <= summary["pipelines_found"]
    assert output["files"][3]["failure"]["code"] == "parse_error"
    report_validator().validate(output)


def test_json_v1_schema_preserves_unknown_diagnostic_and_error_codes(
    tmp_path: Path,
) -> None:
    report = ScanReport(
        files=(
            ScanResult(
                path="future.sh",
                status=FileStatus.CHECKED,
                pipelines_found=1,
                pipelines_checked=1,
                diagnostics=(
                    EngineDiagnostic(
                        kind="future_diagnostic_kind",
                        command_index=0,
                        command="future",
                        line=None,
                        message="future rule output",
                    ),
                ),
            ),
        ),
        run_errors=(RunError("future_runtime_code", "future error", None),),
    )

    output = json.loads(render_json(report, EffectiveConfig(), tmp_path, None, 2))

    assert output["files"][0]["diagnostics"][0]["rule_id"] is None
    assert output["files"][0]["diagnostics"][0]["kind"] == "future_diagnostic_kind"
    assert output["run_errors"][0]["code"] == "future_runtime_code"
    report_validator().validate(output)


def test_c21_quality_corpus_matches_hashes_ground_truth_and_denominators() -> None:
    repository = Path(__file__).parents[2]
    manifest_path = repository / "tests" / "corpus" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assert manifest["corpus_revision"] == "c21-v1"
    assert manifest["license"] == "CC0-1.0"
    assert "no third-party" in manifest["provenance"]
    validator = report_validator()

    status_counts: Counter[str] = Counter()
    coverage_event_counts: Counter[str] = Counter()
    model_coverage: Counter[str] = Counter()
    pipeline_files = 0
    pipelines_found = 0
    pipelines_checked = 0
    correct_supported: list[tuple[dict[str, object], int]] = []
    intentional_defect_detection = 0
    intentional_defect_exit_codes: list[int] = []
    verified_contract_defect_cases = 0

    for case in manifest["cases"]:
        assert case["license"] == "CC0-1.0"
        assert case["source_revision"] == manifest["corpus_revision"]
        script = repository / case["path"]
        script_bytes = script.read_bytes()
        assert hashlib.sha256(script_bytes).hexdigest() == case["sha256"]
        assert b"SPDX-License-Identifier: CC0-1.0" in script_bytes

        completed = run_cli(repository, "--format", "json", case["path"])
        report = json.loads(completed.stdout)
        validator.validate(report)
        expected = case["expected"]
        file_result = report["files"][0]

        assert report["tool"]["version"] == manifest["analysis_context"][
            "tool_version"
        ]
        for key in ("rt_revision", "engine_build_id", "model_profile"):
            assert report["tool"][key] == manifest["analysis_context"][key]

        assert completed.returncode == expected["exit_code"]
        assert file_result["status"] == expected["status"]
        assert file_result["pipelines_found"] == expected["pipelines_found"]
        assert file_result["pipelines_checked"] == expected["pipelines_checked"]
        actual_diagnostics = [
            {
                key: diagnostic[key]
                for key in ("rule_id", "kind", "severity", "evidence")
            }
            for diagnostic in file_result["diagnostics"]
        ]
        assert actual_diagnostics == expected["diagnostics"]
        assert report["summary"]["coverage_event_counts"] == expected[
            "coverage_event_counts"
        ]

        status_counts[file_result["status"]] += 1
        coverage_event_counts.update(report["summary"]["coverage_event_counts"])
        file_summary = report["summary"]
        model_summary = file_summary["model_coverage"]
        for key in (
            "records",
            "models_present",
            "invocations_supported",
            "exact",
            "approximate",
            "unverified",
            "generic_fallbacks",
        ):
            model_coverage[key] += model_summary[key]
        if file_result["pipelines_found"]:
            pipeline_files += 1
        pipelines_found += file_summary["pipelines_found"]
        pipelines_checked += file_summary["pipelines_checked"]

        if case["ground_truth"] == "correct_supported":
            correct_supported.append((case, completed.returncode))
        if case["ground_truth"] == "intentional_assertion_defect":
            intentional_defect_exit_codes.append(completed.returncode)
            intentional_defect_detection += any(
                diagnostic["rule_id"] == "RTC002"
                for diagnostic in file_result["diagnostics"]
            )
        if case["ground_truth"] == "verified_contract_defect":
            verified_contract_defect_cases += 1

    baseline = manifest["quality_baseline"]
    assert len(manifest["cases"]) == baseline["selected_files"]
    actual_status_counts = {
        status: status_counts[status]
        for status in ("checked", "partial", "no_pipeline", "failed")
    }
    assert actual_status_counts == baseline["status_counts"]
    assert pipeline_files == baseline["pipeline_bearing_files"]
    assert pipelines_found == baseline["pipelines_found"]
    assert pipelines_checked == baseline["pipelines_checked"]
    assert {
        key: model_coverage[key]
        for key in baseline["model_coverage"]
    } == baseline["model_coverage"]
    assert dict(coverage_event_counts) == baseline["coverage_event_counts"]

    supported = baseline["correct_supported_pipeline_files"]
    default_error_blocks = sum(exit_code != 0 for _, exit_code in correct_supported)
    assert len(correct_supported) == supported["total"]
    assert len(correct_supported) == supported["passed_without_error"]
    assert default_error_blocks == supported["false_default_blocks"]

    assertion_defects = baseline["intentional_assertion_defects"]
    assert intentional_defect_detection == assertion_defects["diagnosed"]
    assert sum(exit_code != 0 for exit_code in intentional_defect_exit_codes) == (
        assertion_defects["default_error_blocks"]
    )
    contract_defects = baseline["verified_contract_defects"]
    assert verified_contract_defect_cases == baseline["verified_contract_defects"][
        "total"
    ]
    assert contract_defects["diagnosed"] == verified_contract_defect_cases
    assert contract_defects["default_error_blocks"] == 0


def test_manual_concretization_is_bounded_and_workspace_scoped(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    scripts = workspace / "scripts"
    scripts.mkdir()
    concrete_file = scripts / "input.txt"
    concrete_file.write_text("needle\nother\n", encoding="utf-8")
    script = scripts / "deploy.sh"
    script.write_text(
        '# @concretize INPUT : "input.txt"\ncat "$INPUT" | cat\n',
        encoding="utf-8",
    )

    completed = run_cli(
        workspace,
        "--format",
        "json",
        "--concretize",
        "scripts/deploy.sh",
    )

    assert completed.returncode == 0
    report = json.loads(completed.stdout)
    result = report["files"][0]
    assert result["environment_dependent"] is True
    assert any(
        diagnostic["witness"] == "other"
        for diagnostic in result["diagnostics"]
    )
    assert any(
        event["kind"] == "assumed_context"
        and event["reason"] == "concretized_file"
        and "input.txt" in event["message"]
        for event in result["coverage_events"]
    )

    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("outside\n", encoding="utf-8")
    outside_script = scripts / "outside.sh"
    outside_script.write_text(
        f'# @concretize INPUT : "{outside_file}"\ncat "$INPUT" | cat\n',
        encoding="utf-8",
    )
    blocked = run_cli(
        workspace,
        "--format",
        "json",
        "--concretize",
        "scripts/outside.sh",
    )

    assert blocked.returncode == 0
    blocked_result = json.loads(blocked.stdout)["files"][0]
    assert blocked_result["environment_dependent"] is False
    assert any(
        event["kind"] == "concretization_unavailable"
        and event["reason"] == "path_outside_workspace"
        for event in blocked_result["coverage_events"]
    )

    large_file = scripts / "large.txt"
    large_file.write_bytes(b"x" * (1024 * 1024 + 1))
    large_script = scripts / "large.sh"
    large_script.write_text(
        '# @concretize INPUT : "large.txt"\ncat "$INPUT" | cat\n',
        encoding="utf-8",
    )
    oversized = run_cli(
        workspace,
        "--format",
        "json",
        "--concretize",
        "scripts/large.sh",
    )

    assert oversized.returncode == 0
    oversized_result = json.loads(oversized.stdout)["files"][0]
    assert oversized_result["environment_dependent"] is False
    assert any(
        event["kind"] == "concretization_unavailable"
        and event["reason"] == "file_too_large"
        for event in oversized_result["coverage_events"]
    )

    unused_script = scripts / "unused.sh"
    unused_script.write_text(
        '# @concretize UNUSED : "input.txt"\necho abc | echo done\n',
        encoding="utf-8",
    )
    unused = run_cli(
        workspace,
        "--format",
        "json",
        "--concretize",
        "scripts/unused.sh",
    )

    assert unused.returncode == 0
    unused_result = json.loads(unused.stdout)["files"][0]
    assert unused_result["environment_dependent"] is False
    assert any(
        event["kind"] == "concretization_unavailable"
        and event["reason"] == "unreferenced"
        for event in unused_result["coverage_events"]
    )


def test_cli_enforces_partial_and_minimum_checked_pipeline_options(
    tmp_path: Path,
) -> None:
    (tmp_path / "compound.sh").write_text(
        'echo abc | while IFS= read -r line; do echo "$line"; done | echo done\n',
        encoding="utf-8",
    )
    (tmp_path / "plain.sh").write_text("echo no pipeline\n", encoding="utf-8")

    incomplete = run_cli(
        tmp_path,
        "--format",
        "json",
        "--fail-on-incomplete",
        "compound.sh",
    )
    no_pipeline = run_cli(
        tmp_path,
        "--format",
        "json",
        "--require-checked-pipeline",
        "plain.sh",
    )

    assert incomplete.returncode == 2
    assert json.loads(incomplete.stdout)["files"][0]["status"] == "partial"
    assert no_pipeline.returncode == 2
    assert json.loads(no_pipeline.stdout)["run_errors"][0]["code"] == "no_checked_pipeline"


def test_cli_returns_two_when_the_report_output_pipe_is_closed(
    tmp_path: Path,
) -> None:
    script = tmp_path / "deploy.sh"
    script.write_text("echo abc | cat\n", encoding="utf-8")
    process = subprocess.Popen(
        [str(rtcheck_executable()), "--format", "json", "deploy.sh"],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None and process.stderr is not None
    process.stdout.close()
    stderr = process.stderr.read()
    return_code = process.wait(timeout=10)

    assert return_code == 2
    assert "output_error" in stderr
