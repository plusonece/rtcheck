from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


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
    assert report["schema_version"] == 0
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


def test_cli_does_not_claim_unimplemented_github_format(tmp_path: Path) -> None:
    (tmp_path / "deploy.sh").write_text("echo abc | cat\n", encoding="utf-8")

    github = run_cli(tmp_path, "--format", "github", "deploy.sh")

    assert github.returncode == 2
    assert "not available" in github.stderr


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
