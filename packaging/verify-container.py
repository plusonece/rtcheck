"""Compare the fixed container image with the local CLI on one shell fixture."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


SAMPLE = (
    '# @assert_output "echo producer" : "expected"\n'
    "echo producer | echo consumer\n"
)


def run(command: list[str], workspace: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=workspace,
        capture_output=True,
        check=False,
        env=os.environ.copy(),
        text=True,
    )


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: verify-container.py IMAGE_REFERENCE", file=sys.stderr)
        return 2

    image = sys.argv[1]
    local_cli = Path(sys.executable).with_name("rtcheck")
    if not local_cli.is_file():
        print(f"rtcheck executable not found next to {sys.executable}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="rtcheck-container-check-") as root_text:
        workspace = Path(root_text)
        workspace.chmod(0o755)
        (workspace / "deploy.sh").write_text(SAMPLE, encoding="utf-8")
        cases = (
            ("default error threshold", ("--require-checked-pipeline",), 0),
            ("warning threshold", ("--fail-on", "warning"), 1),
        )
        for name, options, expected_exit in cases:
            arguments = ["--format", "json", *options, "deploy.sh"]
            local = run([str(local_cli), *arguments], workspace)
            container = run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--read-only",
                    "--tmpfs",
                    "/tmp:rw,nosuid,size=512m,mode=1777",
                    "--mount",
                    f"type=bind,source={workspace},target=/workspace,readonly",
                    "--workdir",
                    "/workspace",
                    image,
                    *arguments,
                ],
                workspace,
            )
            if local.returncode != expected_exit:
                print(
                    f"local {name} case returned {local.returncode}: "
                    f"{local.stdout}{local.stderr}",
                    file=sys.stderr,
                )
                return 1
            if container.returncode != expected_exit:
                print(
                    f"container {name} case returned {container.returncode}: "
                    f"{container.stdout}{container.stderr}",
                    file=sys.stderr,
                )
                return 1
            try:
                local_report = json.loads(local.stdout)
                container_report = json.loads(container.stdout)
            except json.JSONDecodeError as error:
                print(f"{name} case did not emit JSON: {error}", file=sys.stderr)
                return 1
            if local_report != container_report:
                print(f"{name} case differs between CLI and container", file=sys.stderr)
                print(
                    json.dumps(
                        {"cli": local_report, "container": container_report},
                        ensure_ascii=False,
                        indent=2,
                    ),
                    file=sys.stderr,
                )
                return 1

    print("CLI and container report and exit-code parity passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
