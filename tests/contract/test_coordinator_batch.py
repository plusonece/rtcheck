from __future__ import annotations

from pathlib import Path

from rtcheck.coordinator import run_scan_plan
from rtcheck.result import FileStatus, ScanPlan


def test_batch_reuses_one_worker_and_produces_order_independent_results(
    tmp_path: Path,
) -> None:
    mismatch = tmp_path / "mismatch.sh"
    mismatch.write_text(
        '# @assert_output "echo abc" : "def"\necho abc | echo done\n',
        encoding="utf-8",
    )
    no_pipeline = tmp_path / "plain.sh"
    no_pipeline.write_text("echo no pipeline\n", encoding="utf-8")
    plan = ScanPlan(
        workspace=tmp_path,
        paths=(mismatch, no_pipeline, mismatch),
    )

    execution = run_scan_plan(plan)

    assert execution.worker_pid is not None
    assert execution.worker_startup_ms > 0
    assert len(execution.report.files) == 3
    assert [result.path for result in execution.report.files] == [
        "mismatch.sh",
        "plain.sh",
        "mismatch.sh",
    ]
    assert execution.report.files[0] == execution.report.files[2]
    assert execution.report.files[0].diagnostics[0].witness == "abc"
    assert execution.report.files[0].model_coverage[0].precision == "exact"
    assert execution.report.files[1].status == FileStatus.NO_PIPELINE
    assert execution.report.run_errors == ()


def test_file_level_failure_preserves_later_results_in_the_same_worker(
    tmp_path: Path,
) -> None:
    invalid_encoding = tmp_path / "invalid.sh"
    invalid_encoding.write_bytes(b"echo \xff | cat\n")
    valid = tmp_path / "valid.sh"
    valid.write_text("echo abc | grep -F abc\n", encoding="utf-8")

    execution = run_scan_plan(
        ScanPlan(
            workspace=tmp_path,
            paths=(invalid_encoding, valid),
        )
    )

    assert [result.status for result in execution.report.files] == [
        FileStatus.FAILED,
        FileStatus.CHECKED,
    ]
    assert execution.report.files[0].failure is not None
    assert execution.report.files[0].failure.code == "decode_error"
    assert execution.report.files[1].status == FileStatus.CHECKED
    assert [item.kind for item in execution.report.files[1].diagnostics] == [
        "heuristic_violation"
    ]
    assert "does not transform its input" in execution.report.files[1].diagnostics[
        0
    ].message
    assert all(
        item.invocation_supported
        for item in execution.report.files[1].model_coverage
    )
    assert execution.report.run_errors == ()
