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
    diagnostic = report["files"][0]["diagnostics"][0]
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
    assert json.loads(suppressed.stdout)["files"][0]["diagnostics"] == []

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


def test_cli_does_not_claim_unimplemented_formats_or_concretization(
    tmp_path: Path,
) -> None:
    (tmp_path / "deploy.sh").write_text("echo abc | cat\n", encoding="utf-8")

    github = run_cli(tmp_path, "--format", "github", "deploy.sh")
    concrete = run_cli(tmp_path, "--concretize", "deploy.sh")

    assert github.returncode == 2
    assert "not available" in github.stderr
    assert concrete.returncode == 2
    assert "not available yet" in concrete.stdout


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
