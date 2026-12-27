from __future__ import annotations

import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from rtcheck.runtime_env import create_engine_environment


def test_rt_ignores_personal_models_aliases_and_unbounded_file_annotations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    java_path = shutil.which("java")
    assert java_path is not None
    java_home = Path(java_path).resolve().parent.parent

    personal_data = tmp_path / "personal-data"
    personal_types = personal_data / "rt" / "types"
    personal_types.mkdir(parents=True)
    (personal_types / "cat.yaml").write_text(
        "input: '.*'\noutput: 'PERSONAL_OVERRIDE'\n",
        encoding="utf-8",
    )
    (personal_types / "aliases.json").write_text(
        json.dumps({"private-alias": "PRIVATE_PATTERN"}),
        encoding="utf-8",
    )

    concrete_file = tmp_path / "private-input.txt"
    concrete_file.write_text("PRIVATE_FILE_CONTENT\n", encoding="utf-8")
    script = tmp_path / "sample.sh"
    script.write_text(
        f'# @concretize INPUT : "{concrete_file}"\ncat "$INPUT" | cat\n',
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(tmp_path / "personal-home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(personal_data))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "personal-python"))
    environment = create_engine_environment(tmp_path / "worker", java_home)

    source = textwrap.dedent(
        """
        import json
        import sys
        from pathlib import Path

        from rtcheck.rt_isolation import install_default_guards

        blocked = []
        install_default_guards(lambda path, script: blocked.append(path))
        from rt.regular_types.database import registry
        from rt.shell import parser

        pipelines = list(parser.parse_pipelines(Path(sys.argv[1])))
        annotation = pipelines[0].env["INPUT"][0]
        print(json.dumps({
            "user_models": sorted(registry._load_user_yaml_resolvers()),
            "private_alias": registry.resolve_type_from_name("private-alias"),
            "annotation_pattern": annotation.regex,
            "blocked_paths": blocked,
        }))
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", source, str(script)],
        capture_output=True,
        check=False,
        env=environment,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result == {
        "user_models": [],
        "private_alias": None,
        "annotation_pattern": ".*",
        "blocked_paths": [str(concrete_file)],
    }
