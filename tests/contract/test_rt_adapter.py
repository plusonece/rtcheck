from __future__ import annotations

import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

from rtcheck.runtime_env import create_engine_environment
from rtcheck.limits import MAX_SOURCE_BYTES


def test_adapter_preserves_results_and_reports_unsupported_pipeline_structure(
    tmp_path: Path,
) -> None:
    java_path = shutil.which("java")
    assert java_path is not None
    java_home = Path(java_path).resolve().parent.parent

    concrete_data = tmp_path / "concrete-data.txt"
    concrete_data.write_text("SECRET_DATA_FROM_DISK\n", encoding="utf-8")
    non_execution_marker = tmp_path / "must-not-be-created"

    samples = {
        "multiple.sh": "echo one | echo first\necho two | echo second\n",
        "mixed.sh": (
            "echo one | echo first\n"
            'echo abc | while IFS= read -r line; do echo "$line"; done | echo done\n'
        ),
        "mismatch.sh": "echo abc | cat\n",
        "approximate-mismatch.sh": 'echo "$VALUE" | cat\n',
        "fallback-mismatch.sh": "missingcmd | cat\n",
        "compound.sh": (
            'echo abc | while IFS= read -r line; do echo "$line"; done | echo done\n'
        ),
        "redirection.sh": "echo abc | cat > output.txt\n",
        "concretize.sh": (
            f'# @concretize INPUT : "{concrete_data}"\n'
            'cat "$INPUT" | echo done\n'
        ),
        "output-assertion.sh": (
            '# @assert_output "echo abc" : "def"\n'
            "echo abc | echo done\n"
        ),
        "heuristic-with-assertion.sh": (
            '\u2003 # @assert_output "echo done" : "different"\n'
            "echo abc | echo done\n"
        ),
        "empty-output-contains-assertion.sh": (
            '# @assert_output_contains "grep -F needle" : "match"\n'
            "echo absent | grep -F needle\n"
        ),
        "unchanged-grep.sh": "echo match | grep -F match\n",
        "variable-output-noop.sh": 'echo "$PAYLOAD" | grep -F token\n',
        "input-assertion.sh": (
            '# @assert_input "echo abc" : "def"\n'
            "echo abc | echo done\n"
        ),
        "input-assertion-with-model.sh": (
            '# @assert_input "cat" : "def"\n'
            "echo abc | cat\n"
        ),
        "arrow-input-assertion.sh": (
            '# @assert "def" -> "echo abc"\n'
            "echo abc | echo done\n"
        ),
        "contains-assertion.sh": (
            '# @assert_output_contains "echo abc" : "def"\n'
            "echo abc | echo done\n"
        ),
        "input-contains-assertion.sh": (
            '# @assert_input_contains "echo done" : "safe"\n'
            "echo abc | echo done\n"
        ),
        "assume-output.sh": (
            '# @assume_output "echo done" : "safe"\n'
            "echo abc | echo done | cat\n"
        ),
        "assume-input.sh": (
            '# @assume_input "cat" : "safe"\n'
            "echo abc | cat\n"
        ),
        "file-assumption.sh": (
            '# @file records.txt : "safe"\n'
            "cat records.txt | echo done\n"
        ),
        "source-assumption-isolation.sh": (
            '# @var VALUE : "safe"\n'
            "echo $VALUE | cat\n"
            "echo abc | cat\n"
        ),
        "no-pipeline.sh": "echo no pipeline\n",
        "invalid-syntax.sh": "echo text |\n",
        "not-executed.sh": f"touch {non_execution_marker} | echo done\n",
    }
    paths: list[Path] = []
    for name, source in samples.items():
        path = tmp_path / name
        path.write_text(source, encoding="utf-8")
        paths.append(path)
    invalid_encoding = tmp_path / "invalid-encoding.sh"
    invalid_encoding.write_bytes(b"echo \xff | cat\n")
    paths.append(invalid_encoding)
    oversized_source = tmp_path / "oversized.sh"
    oversized_source.write_bytes(b"#" * (MAX_SOURCE_BYTES + 1))
    paths.append(oversized_source)

    source = textwrap.dedent(
        """
        import json
        import sys
        from dataclasses import asdict
        from pathlib import Path

        from rtcheck import rt_adapter as adapter_module
        from rtcheck.result import ScanPlan
        from rtcheck.rt_adapter import RTAdapter
        adapter = RTAdapter()
        from rt.regular_types.stream_type import StreamType

        root = Path(sys.argv[1])
        paths = tuple(root / name for name in json.loads(sys.argv[2]))
        report = adapter.analyze_plan(ScanPlan(root, paths))
        results = []
        for result in report.files:
            results.append({
                "path": result.path,
                "status": result.status.value,
                "pipelines_found": result.pipelines_found,
                "pipelines_checked": result.pipelines_checked,
                "diagnostics": [asdict(item) for item in result.diagnostics],
                "coverage_events": [asdict(item) for item in result.coverage_events],
                "model_coverage": [asdict(item) for item in result.model_coverage],
                "model_coverage_omitted": result.model_coverage_omitted,
                "failure": asdict(result.failure) if result.failure else None,
            })
        actual = StreamType.from_pattern("a\\tb")
        expected = StreamType.from_pattern("a[0-9]b")
        _, raw_witness = actual.is_subtype(expected, with_witness=True)
        adapter_module._independent_heuristics = lambda: ()
        without_heuristics = adapter.analyze_plan(ScanPlan(
            root, (root / "heuristic-with-assertion.sh",)
        ))
        print(json.dumps({
            "results": results,
            "raw_witness": raw_witness,
            "without_heuristics": [
                asdict(item) for item in without_heuristics.files[0].diagnostics
            ],
        }))
        """
    )
    environment = create_engine_environment(tmp_path / "worker", java_home)
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            source,
            str(tmp_path),
            json.dumps([path.name for path in paths]),
        ],
        capture_output=True,
        check=False,
        env=environment,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    results = {result["path"]: result for result in report["results"]}

    assert results["multiple.sh"]["status"] == "checked"
    assert results["multiple.sh"]["pipelines_found"] == 2
    assert results["multiple.sh"]["pipelines_checked"] == 2

    mixed = results["mixed.sh"]
    assert mixed["status"] == "partial"
    assert mixed["pipelines_found"] == 2
    assert mixed["pipelines_checked"] == 1

    mismatch = results["mismatch.sh"]
    assert mismatch["status"] == "partial"
    assert len(mismatch["diagnostics"]) == 1
    assert mismatch["diagnostics"][0]["kind"] == "input_mismatch"
    assert mismatch["diagnostics"][0]["evidence"] == "potential"
    assert mismatch["diagnostics"][0]["evidence_limits"] == ["unverified_model"]
    assert mismatch["diagnostics"][0]["producer"] == "echo"
    assert mismatch["diagnostics"][0]["consumer"] == "cat"
    assert mismatch["model_coverage"][0]["command"] == "echo"
    assert mismatch["model_coverage"][0]["invocation_supported"] is True
    assert mismatch["model_coverage"][1]["command"] == "cat"
    assert mismatch["model_coverage"][1]["model_present"] is True
    assert mismatch["model_coverage"][1]["invocation_supported"] is False
    assert mismatch["model_coverage"][1]["precision"] == "unverified"
    assert any(
        event["kind"] == "unmodeled_command"
        and event["reason"] == "no_verified_invocation"
        for event in mismatch["coverage_events"]
    )

    approximate_mismatch = next(
        item
        for item in results["approximate-mismatch.sh"]["diagnostics"]
        if item["kind"] == "input_mismatch"
    )
    assert approximate_mismatch["evidence"] == "potential"
    assert approximate_mismatch["evidence_limits"] == [
        "model_approximation",
        "unverified_model",
    ]

    fallback_mismatch = next(
        item
        for item in results["fallback-mismatch.sh"]["diagnostics"]
        if item["kind"] == "input_mismatch"
    )
    assert fallback_mismatch["model_basis"] == "fallback"
    assert fallback_mismatch["evidence"] == "potential"
    assert fallback_mismatch["evidence_limits"] == [
        "unknown_input",
        "model_fallback",
        "unverified_model",
    ]

    compound = results["compound.sh"]
    assert compound["status"] == "partial"
    assert compound["pipelines_found"] == 1
    assert compound["pipelines_checked"] == 0
    assert compound["coverage_events"][0]["kind"] == "unsupported_pipeline"
    assert "WhileNode" in compound["coverage_events"][0]["message"]

    redirection = results["redirection.sh"]
    assert redirection["status"] == "partial"
    assert redirection["coverage_events"][0]["command"] == "cat"
    assert not (tmp_path / "output.txt").exists()

    concretize = results["concretize.sh"]
    assert concretize["status"] == "partial"
    assert concretize["coverage_events"][0]["kind"] == "concretization_unavailable"
    assert concretize["coverage_events"][0]["reason"] == "disabled"
    assert concretize["coverage_events"][0]["line"] == 1
    assert "SECRET_DATA_FROM_DISK" not in completed.stdout

    output_assertion = results["output-assertion.sh"]["diagnostics"][0]
    assert output_assertion["kind"] == "assertion_violation"
    assert output_assertion["line"] == 1
    assert output_assertion["expected_type"] == "def"

    heuristic_with_assertion = results["heuristic-with-assertion.sh"]
    assert [item["kind"] for item in heuristic_with_assertion["diagnostics"]] == [
        "heuristic_violation",
        "assertion_violation",
    ]
    assert heuristic_with_assertion["diagnostics"][0]["evidence"] == "heuristic"
    assert heuristic_with_assertion["diagnostics"][0]["command"] == "echo"
    assert heuristic_with_assertion["diagnostics"][1]["line"] == 1
    assert heuristic_with_assertion["diagnostics"][0]["column"] is None
    assert heuristic_with_assertion["diagnostics"][1]["column"] == 3
    assert [
        item
        for item in heuristic_with_assertion["diagnostics"]
        if item["kind"] != "heuristic_violation"
    ] == report["without_heuristics"]

    empty_output_assertion = results["empty-output-contains-assertion.sh"]
    contains_violations = [
        item
        for item in empty_output_assertion["diagnostics"]
        if item["kind"] == "contains_violation"
    ]
    assert len(contains_violations) == 1
    assert contains_violations[0]["line"] == 1
    assert contains_violations[0]["witness"] == "match"

    unchanged_grep = results["unchanged-grep.sh"]
    assert [item["kind"] for item in unchanged_grep["diagnostics"]] == [
        "heuristic_violation"
    ]
    assert unchanged_grep["diagnostics"][0]["message"] == (
        "'grep' does not transform its input"
    )

    variable_output_noop = results["variable-output-noop.sh"]
    assert variable_output_noop["diagnostics"] == []

    input_assertion = results["input-assertion.sh"]["diagnostics"][0]
    assert input_assertion["kind"] == "assertion_violation"
    assert input_assertion["line"] == 1
    assert "input violates an RT assertion" in input_assertion["message"]

    input_assertion_with_model = results["input-assertion-with-model.sh"]
    assert [item["kind"] for item in input_assertion_with_model["diagnostics"]] == [
        "assertion_violation",
        "input_mismatch",
    ]
    assert input_assertion_with_model["diagnostics"][0]["line"] == 1
    assert input_assertion_with_model["diagnostics"][1]["line"] == 2
    assert input_assertion_with_model["diagnostics"][1]["evidence_limits"] == [
        "unverified_model"
    ]

    arrow_input_assertion = results["arrow-input-assertion.sh"]["diagnostics"][0]
    assert arrow_input_assertion["kind"] == "assertion_violation"
    assert arrow_input_assertion["line"] == 1

    contains_assertion = results["contains-assertion.sh"]["diagnostics"][0]
    assert contains_assertion["kind"] == "contains_violation"
    assert contains_assertion["line"] == 1
    assert contains_assertion["witness"] == "def"

    input_contains_assertion = next(
        item
        for item in results["input-contains-assertion.sh"]["diagnostics"]
        if item["kind"] == "contains_violation"
    )
    assert input_contains_assertion["kind"] == "contains_violation"
    assert input_contains_assertion["line"] == 1
    assert input_contains_assertion["witness"] == "safe"

    assumed_output = results["assume-output.sh"]
    assert assumed_output["status"] == "partial"
    assert any(
        event["kind"] == "assumed_context"
        and event["line"] == 1
        and event["command"] == "echo"
        for event in assumed_output["coverage_events"]
    )
    assumed_output_mismatch = next(
        item
        for item in assumed_output["diagnostics"]
        if item["kind"] == "input_mismatch"
    )
    assert "assumed_context" in assumed_output_mismatch["evidence_limits"]

    assumed_input = results["assume-input.sh"]
    assert any(
        event["kind"] == "assumed_context"
        and event["line"] == 1
        and event["command"] == "cat"
        for event in assumed_input["coverage_events"]
    )

    file_assumption = results["file-assumption.sh"]
    assert any(
        event["kind"] == "assumed_context"
        and event["line"] == 1
        and event["command"] == "cat"
        and event["reason"] == "file_annotation"
        for event in file_assumption["coverage_events"]
    )

    isolated_assumption = results["source-assumption-isolation.sh"]
    assert len(isolated_assumption["diagnostics"]) == 2
    assert "assumed_context" in isolated_assumption["diagnostics"][0]["evidence_limits"]
    assert "assumed_context" not in isolated_assumption["diagnostics"][1]["evidence_limits"]

    assert results["no-pipeline.sh"]["status"] == "no_pipeline"
    assert results["invalid-syntax.sh"]["failure"]["code"] == "parse_error"
    assert results["invalid-encoding.sh"]["failure"]["code"] == "decode_error"
    assert results["oversized.sh"]["failure"]["code"] == "resource_limit"
    assert not non_execution_marker.exists()
    assert report["raw_witness"] == "a\tb"
