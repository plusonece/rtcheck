from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

from rtcheck.model_support import option_shapes
from rtcheck.runtime_env import create_engine_environment


def _java_home() -> Path:
    executable = shutil.which("java")
    assert executable is not None
    return Path(executable).resolve().parent.parent


def test_nonstandard_option_names_and_values_are_redacted() -> None:
    class ParsedOption:
        def get_name(self) -> str:
            return "--token=topsecret"

        def get_arg(self) -> str:
            return "topsecret"

    shapes = option_shapes(SimpleNamespace(flag_option_list=[ParsedOption()]))

    assert shapes[0].name == "<nonstandard-option>"
    assert shapes[0].has_argument is True
    assert shapes[0].argument_shape == "portable_ascii_literal"
    assert "topsecret" not in repr(shapes)


def test_controlled_reference_tools_match_reviewed_model_semantics() -> None:
    echo = shutil.which("echo")
    grep = shutil.which("grep")
    assert echo is not None
    assert grep is not None
    environment = {**os.environ, "LC_ALL": "C"}

    echo_result = subprocess.run(
        [echo, "needle"],
        capture_output=True,
        check=False,
        env=environment,
    )
    grep_result = subprocess.run(
        [grep, "-F", "needle"],
        input=b"needle\nother\n",
        capture_output=True,
        check=False,
        env=environment,
    )
    grep_no_match = subprocess.run(
        [grep, "-F", "missing"],
        input=b"needle\nother\n",
        capture_output=True,
        check=False,
        env=environment,
    )

    assert echo_result.returncode == 0
    assert echo_result.stdout == b"needle\n"
    assert grep_result.returncode == 0
    assert grep_result.stdout == b"needle\n"
    assert grep_no_match.returncode == 1
    assert grep_no_match.stdout == b""


def test_model_provenance_distinguishes_coverage_and_redacts_operand_values(
    tmp_path: Path,
) -> None:
    sources = {
        "supported.sh": "echo safe-token | grep -F safe-token\n",
        "approximate.sh": 'echo "$VALUE" | echo "$OTHER"\n',
        "unverified.sh": "echo alpha beta | cat\n",
        "unsupported-option.sh": "echo alpha | grep -i alpha\n",
        "secret-option.sh": "echo safe | grep --token=topsecret safe\n",
        "missing.sh": "missingcmd safe-token | echo done\n",
        "fallback.sh": "echo alpha | grep -F alpha\n",
        "resource-error.sh": "echo alpha | grep -F alpha\n",
        "tampered-model.sh": "echo alpha | grep -F alpha\n",
    }
    for name, source in sources.items():
        (tmp_path / name).write_text(source, encoding="utf-8")

    runner = textwrap.dedent(
        """
        import json
        import sys
        from dataclasses import asdict
        from pathlib import Path

        from rtcheck.rt_adapter import RTAdapter

        adapter = RTAdapter()
        from rt.regular_types.database import registry
        from rt.regular_types.stream_type import StreamType

        root = Path(sys.argv[1])
        names = [
            "supported.sh",
            "approximate.sh",
            "unverified.sh",
            "unsupported-option.sh",
            "secret-option.sh",
            "missing.sh",
        ]
        results = {}
        for name in names:
            result = adapter.analyze_file(root / name, root)
            results[name] = {
                "status": result.status.value,
                "pipelines_checked": result.pipelines_checked,
                "model_coverage": [asdict(item) for item in result.model_coverage],
                "coverage_events": [asdict(item) for item in result.coverage_events],
            }

        pipeline = adapter._parse_snapshot(root / "supported.sh")[0]
        echo_invocation, echo_annotations = pipeline.commands[0]
        grep_invocation, grep_annotations = pipeline.commands[1]
        any_stream = StreamType.from_pattern(".*")
        echo_type = registry.get_type(
            echo_invocation, echo_annotations, pipeline.env
        ).apply(any_stream, {})
        grep_model = registry.get_type(
            grep_invocation, grep_annotations, pipeline.env
        )
        grep_input = StreamType.from_pattern("safe-token").union(
            StreamType.from_pattern("other-token")
        )
        grep_output = grep_model.apply(grep_input, {})
        no_match_output = grep_model.apply(
            StreamType.from_pattern("other-token"), {}
        )
        expected_echo = StreamType.from_pattern("safe-token")
        any_record = StreamType.from_pattern(".*")
        literal_with_n = StreamType.from_pattern("input")
        results["reference_model_check"] = {
            "echo_exact": echo_type.is_subtype(expected_echo)
            and expected_echo.is_subtype(echo_type),
            "grep_exact_for_text_records": grep_output.is_subtype(expected_echo)
            and expected_echo.is_subtype(grep_output),
            "grep_no_match_is_empty": no_match_output.is_empty(),
            "literal_n_is_preserved": literal_with_n.automaton.run("input"),
            "single_line_profile_rejects_lf": not any_record.automaton.run("a\\nb"),
        }

        registry._populate_cache()
        resolver = registry._cache["grep"]
        original_resolve = resolver.resolve
        resolver.resolve = lambda *args, **kwargs: (_ for _ in ()).throw(
            ValueError("controlled resolver failure")
        )
        result = adapter.analyze_file(root / "fallback.sh", root)
        results["fallback.sh"] = {
            "status": result.status.value,
            "pipelines_checked": result.pipelines_checked,
            "model_coverage": [asdict(item) for item in result.model_coverage],
            "coverage_events": [asdict(item) for item in result.coverage_events],
            "failure": asdict(result.failure) if result.failure else None,
        }
        resolver.resolve = original_resolve

        original_digest = adapter._model_source_digest
        adapter._model_source_digest = lambda model_key, source: "0" * 64
        result = adapter.analyze_file(root / "tampered-model.sh", root)
        results["tampered-model.sh"] = {
            "status": result.status.value,
            "model_coverage": [asdict(item) for item in result.model_coverage],
            "failure": asdict(result.failure) if result.failure else None,
        }
        adapter._model_source_digest = original_digest

        saved_cache = registry._cache
        registry._cache = {}
        registry._loaded = True
        result = adapter.analyze_file(root / "resource-error.sh", root)
        results["resource-error.sh"] = {
            "status": result.status.value,
            "model_coverage": [asdict(item) for item in result.model_coverage],
            "failure": asdict(result.failure) if result.failure else None,
        }
        registry._cache = saved_cache
        print(json.dumps(results, ensure_ascii=False))
        """
    )
    environment = create_engine_environment(tmp_path / "worker", _java_home())
    completed = subprocess.run(
        [sys.executable, "-c", runner, str(tmp_path)],
        capture_output=True,
        check=False,
        env=environment,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert "safe-token" not in completed.stdout
    results = json.loads(completed.stdout)
    assert results["reference_model_check"] == {
        "echo_exact": True,
        "grep_exact_for_text_records": True,
        "grep_no_match_is_empty": True,
        "literal_n_is_preserved": True,
        "single_line_profile_rejects_lf": True,
    }

    supported = results["supported.sh"]
    assert supported["status"] == "checked"
    assert supported["pipelines_checked"] == 1
    assert [item["precision"] for item in supported["model_coverage"]] == [
        "exact",
        "approximate",
    ]
    assert all(item["invocation_supported"] for item in supported["model_coverage"])
    grep_coverage = supported["model_coverage"][1]
    assert grep_coverage["model_source"] == "rt_extended_python"
    assert grep_coverage["parsed_options"] == [
        {"name": "-F", "has_argument": False, "argument_shape": None}
    ]
    assert grep_coverage["operand_shapes"] == ["portable_ascii_literal"]
    assert supported["coverage_events"][0]["kind"] == "model_approximation"

    approximate = results["approximate.sh"]
    assert approximate["status"] == "checked"
    assert approximate["pipelines_checked"] == 1
    assert [item["precision"] for item in approximate["model_coverage"]] == [
        "approximate",
        "approximate",
    ]
    assert approximate["coverage_events"][0]["kind"] == "model_approximation"
    assert approximate["coverage_events"][0]["occurrences"] == 2

    unverified = results["unverified.sh"]
    assert unverified["status"] == "partial"
    assert unverified["pipelines_checked"] == 0
    cat_coverage = unverified["model_coverage"][1]
    assert cat_coverage["model_present"] is True
    assert cat_coverage["invocation_supported"] is False
    assert cat_coverage["model_source"] == "rt_basic_yaml"
    assert cat_coverage["invocation_reason"] == "no_verified_invocation"

    unsupported_option = results["unsupported-option.sh"]
    assert unsupported_option["model_coverage"][1]["invocation_reason"] == (
        "unsupported_options"
    )
    assert unsupported_option["coverage_events"][0]["reason"] == (
        "unsupported_options"
    )

    secret_option = results["secret-option.sh"]["model_coverage"][1]
    assert "topsecret" not in completed.stdout
    assert secret_option["operand_shapes"] == [
        "option_like",
        "portable_ascii_literal",
    ]

    missing = results["missing.sh"]["model_coverage"][0]
    assert missing["model_present"] is False
    assert missing["model_source"] == "generic_fallback"
    assert missing["resolution"] == "generic_fallback"
    assert missing["invocation_reason"] == "model_missing"

    fallback = results["fallback.sh"]
    assert fallback["status"] == "partial"
    grep_fallback = fallback["model_coverage"][1]
    assert grep_fallback["model_present"] is True
    assert grep_fallback["invocation_supported"] is True
    assert grep_fallback["resolution"] == "generic_fallback"
    assert grep_fallback["precision"] == "unverified"
    assert grep_fallback["fallback_exception"] == "ValueError"
    assert fallback["coverage_events"][0]["kind"] == "model_resolution_fallback"

    resource_error = results["resource-error.sh"]
    assert resource_error["status"] == "failed"
    assert resource_error["failure"]["code"] == "model_resource_error"
    assert all(
        item["resolution"] == "model_resource_error"
        for item in resource_error["model_coverage"]
    )

    tampered = results["tampered-model.sh"]
    assert tampered["status"] == "failed"
    assert tampered["failure"]["code"] == "model_resource_error"
    assert all(
        item["invocation_reason"] == "model_resource_error"
        for item in tampered["model_coverage"]
    )


def test_contract_evidence_follows_pipeline_specific_input_dependencies(
    tmp_path: Path,
) -> None:
    (tmp_path / "evidence.sh").write_text(
        "echo safe | strict\n"
        "tail -n 1 | strict\n",
        encoding="utf-8",
    )
    runner = textwrap.dedent(
        """
        import json
        import sys
        from dataclasses import asdict, replace
        from pathlib import Path

        from rtcheck.rt_adapter import RTAdapter

        root = Path(sys.argv[1])
        adapter = RTAdapter()
        from rt.regular_types.database import registry
        from rt.regular_types.database.resolver import RuleResolver

        registry._populate_cache()
        registry._cache["strict"] = RuleResolver(
            input_type="required", output_type=".*"
        )
        original_records = adapter._command_model_records

        def reviewed_records(commands, command_nodes):
            records, resource_error = original_records(commands, command_nodes)
            records = [
                replace(
                    record,
                    model_source="rt_basic_yaml",
                    invocation_supported=True,
                    precision="exact",
                    target_semantics="controlled exact test contract",
                    invocation_rule="one supported fixture command",
                    precision_basis="the fixture accepts only the literal required",
                    invocation_reason=None,
                )
                if record.command == "strict"
                else record
                for record in records
            ]
            return records, resource_error

        adapter._command_model_records = reviewed_records
        result = adapter.analyze_file(root / "evidence.sh", root)
        print(json.dumps({
            "status": result.status.value,
            "pipelines_checked": result.pipelines_checked,
            "diagnostics": [asdict(item) for item in result.diagnostics],
        }))
        """
    )
    environment = create_engine_environment(tmp_path / "worker", _java_home())
    completed = subprocess.run(
        [sys.executable, "-c", runner, str(tmp_path)],
        capture_output=True,
        check=False,
        env=environment,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["status"] == "partial"
    assert result["pipelines_checked"] == 1
    assert len(result["diagnostics"]) == 2

    constant_output_mismatch, unknown_input_mismatch = result["diagnostics"]
    assert constant_output_mismatch["evidence"] == "contract"
    assert constant_output_mismatch["model_basis"] == "modeled"
    assert constant_output_mismatch["evidence_limits"] == []
    assert constant_output_mismatch["producer"] == "echo"
    assert constant_output_mismatch["consumer"] == "strict"
    assert constant_output_mismatch["witness"] == "safe"

    assert unknown_input_mismatch["evidence"] == "potential"
    assert unknown_input_mismatch["evidence_limits"] == [
        "unknown_input",
        "unverified_model",
    ]
    assert unknown_input_mismatch["producer"] == "tail"
